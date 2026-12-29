# Copyright (c) 2024, AgriTheory and contributors
# For license information, please see license.txt

import base64
import json
import os
import re
import subprocess
import types
import uuid
from mimetypes import guess_type
from pathlib import Path
from urllib.parse import quote, unquote
from urllib.request import urlopen
import tempfile

import filetype
import frappe
from boto3.session import Session
from botocore.config import Config
from botocore.exceptions import ClientError
from frappe import DoesNotExistError, _
from frappe.core.doctype.file.file import (
	FILE_ENCODING_OPTIONS,
	OLE_FILE_SIGNATURE,
	File,
	get_files_path,
)
from frappe.core.doctype.file.utils import decode_file_content, get_content_hash, get_file_name
from frappe.model.rename_doc import rename_doc
from frappe.utils import get_datetime, get_url
from frappe.utils.image import optimize_image, strip_exif_data
from magic import from_buffer
from PIL import UnidentifiedImageError
from werkzeug.datastructures import FileStorage

FILE_URL = "/api/method/retrieve?key={path}"
URL_PREFIXES = ("http://", "https://", "/api/method/retrieve")


class CloudStorageFile(File):
	@File.is_remote_file.getter
	def is_remote_file(self) -> bool:
		"""
		HASH: 1cf7d4fa1df024e36362b7fd8eeadd4e9e7ba998
		REPO: https://github.com/frappe/frappe
		PATH: frappe/core/doctype/file/file.py
		METHOD: is_remote_file
		"""
		if self.file_url:  # type: ignore
			return self.file_url.startswith(URL_PREFIXES)  # type: ignore
		return not self.content

	def validate(self) -> None:
		"""
		HASH: f7df44ed14aa91afd05c17ab7d1cbad5876f6fd7
		REPO: https://github.com/frappe/frappe
		PATH: frappe/core/doctype/file/file.py
		METHOD: validate
		"""
		if self.is_folder:
			if self.file_url:  # type: ignore
				frappe.throw(_("A folder cannot have a File URL"))
			return

		# upstream clears client-supplied hashes for remote files; limit this to external URLs
		# since cloud storage files (/api/method/retrieve) are "remote" but carry server-set hashes
		if self.file_url and self.file_url.startswith(("http://", "https://")):  # type: ignore
			self.content_hash = None

		if not self.flags.associating_files:
			self.associate_files()
		if self.flags.cloud_storage or self.flags.ignore_file_validate:
			return
		self.enforce_public_file_restrictions()

		# must run before handle_is_private_changed, which legitimately rewrites file_url
		if not self.is_new() and self.has_value_changed("file_url"):
			self.file_url = unquote(self.file_url) if self.file_url else ""  # type: ignore
			self.normalize_file_url()
			self.validate_private_file_access()

		if not self.is_remote_file:
			self.custom_validate()
		else:
			self.validate_file_url()

	def custom_validate(self):
		if self.is_folder:
			return

		# Ensure correct formatting and type
		self.file_url = unquote(self.file_url) if self.file_url else ""

		self.validate_attachment_references()

		# when dict is passed to get_doc for creation of new_doc, is_new returns None
		# this case is handled inside handle_is_private_changed
		if not self.is_new() and self.has_value_changed("is_private"):
			self.handle_is_private_changed()

		self.validate_file_path()
		self.validate_file_url()

		config = frappe.conf.cloud_storage_settings
		if not config or config.get("use_local"):
			self.validate_file_on_disk()

		self.file_size = frappe.form_dict.file_size or self.file_size

	def save_file(
		self,
		content: bytes | str | None = None,
		decode=False,
		ignore_existing_file_check=False,
		overwrite=False,
	):
		# write_file (cloud or local) owns naming and dedup; skip Frappe's filesystem rename.
		return super().save_file(
			content=content,
			decode=decode,
			ignore_existing_file_check=ignore_existing_file_check,
			overwrite=True,
		)

	def after_insert(self) -> File:
		"""
		HASH: 1cf7d4fa1df024e36362b7fd8eeadd4e9e7ba998
		REPO: https://github.com/frappe/frappe
		PATH: frappe/core/doctype/file/file.py
		METHOD: after_insert
		"""
		if self.attached_to_doctype and self.attached_to_name and not self.file_association:  # type: ignore
			if not self.content_hash and "/api/method/retrieve" in self.file_url:  # type: ignore
				associated_doc = frappe.get_value("File", {"file_url": self.file_url}, "name")  # type: ignore
			else:
				associated_doc = frappe.get_value(
					"File",
					{"content_hash": self.content_hash, "name": ["!=", self.name], "is_folder": False},  # type: ignore
				)
			if associated_doc and associated_doc != self.name:
				self.db_set(
					"file_url", ""
				)  # this is done to prevent deletion of the remote file with the delete_file hook
				rename_doc(
					self.doctype,
					self.name,
					associated_doc,
					merge=True,
					force=True,
					show_alert=False,
					ignore_permissions=True,
					# validate=False,
				)
			if associated_doc:
				# backfill from the surviving File's own URL: this File's URL was cleared above,
				# and when matched by content hash it never pointed at the stored object anyway
				existing_url, existing_key = frappe.db.get_value(
					"File", associated_doc, ["file_url", "s3_key"]
				)
				if not existing_key and existing_url and "key=" in existing_url:
					s3_key = existing_url.split("key=")[1].split("&")[0]
					frappe.db.set_value("File", associated_doc, "s3_key", s3_key)
					frappe.db.commit()
		elif self.attached_to_doctype and self.attached_to_name and self.file_name:  # type: ignore
			associated_doc = frappe.db.get_value(
				"File",
				{
					"file_name": ["=", self.file_name],
					"content_hash": self.content_hash,
					"name": ["!=", self.name],
					"is_folder": False,
				},
				"name",  # type: ignore
			)
			if associated_doc:
				doc = frappe.get_doc("File", associated_doc)
				# Merge file associations
				doc.append(
					"file_association",
					add_child_file_association(
						self.attached_to_doctype,  # type: ignore
						self.attached_to_name,  # type: ignore
					),
				)
				already_linked = any(version.version == self.content_hash for version in self.versions)
				if not already_linked:
					doc.append(
						"versions",
						{
							"version": str(self.content_hash),
							"user": frappe.session.user,
							"timestamp": get_datetime(),
						},
					)
				doc.save()
				frappe.delete_doc("File", self.name, ignore_permissions=True)

	def on_trash(self) -> None:
		"""
		HASH: 1cf7d4fa1df024e36362b7fd8eeadd4e9e7ba998
		REPO: https://github.com/frappe/frappe
		PATH: frappe/core/doctype/file/file.py
		METHOD: on_trash
		"""
		user_roles = frappe.get_roles(frappe.session.user)
		if (
			frappe.session.user != "Administrator"
			and "System Manager" not in user_roles
			and (frappe.get_value(self.attached_to_doctype, self.attached_to_name, "docstatus") == 1)  # type: ignore
		):
			frappe.throw(
				_("This file is attached to a submitted document and cannot be deleted"),
				frappe.PermissionError,
			)
		if self.is_home_folder or self.is_attachments_folder:
			frappe.throw(_("Cannot delete Home and Attachments folders"))
		if len(self.file_association) > 0:
			return
		self.validate_empty_folder()
		frappe.db.after_commit.add(self._delete_file_on_disk)
		# even though the code is unreachable, we're keeping it here for reference
		if not self.is_folder and len(self.file_association) > 0:
			self.add_comment_in_reference_doc("Attachment Removed", _("Removed {0}").format(self.file_name))

	def associate_files(
		self, attached_to_doctype: str | None = None, attached_to_name: str | None = None
	) -> None:
		attached_to_doctype = attached_to_doctype or self.attached_to_doctype  # type: ignore
		attached_to_name = attached_to_name or self.attached_to_name  # type: ignore

		if not attached_to_doctype:
			return
		if not self.file_url:  # type: ignore
			client = get_cloud_storage_client()
			path = get_file_path(self, client.folder)
			self.file_url = FILE_URL.format(path=path)
		if not self.content_hash and "/api/method/retrieve" in self.file_url:  # type: ignore
			associated_doc = frappe.get_value("File", {"file_url": self.file_url}, "name")  # type: ignore
		else:
			associated_doc = frappe.get_value(
				"File",
				{"content_hash": self.content_hash, "name": ["!=", self.name], "is_folder": False},  # type: ignore
			)
		if associated_doc and associated_doc != self.name:
			existing_file = frappe.get_doc("File", associated_doc)
			existing_file.attached_to_doctype = attached_to_doctype
			existing_file.attached_to_name = attached_to_name
			already_linked = any(
				assoc.link_doctype == attached_to_doctype and assoc.link_name == attached_to_name
				for assoc in existing_file.file_association
			)
			if not already_linked:
				existing_file.append(
					"file_association",
					add_child_file_association(attached_to_doctype, attached_to_name),
				)
			# saving runs validate(), which would call associate_files() again and recurse
			existing_file.flags.associating_files = True
			existing_file.save()
		else:
			if self.file_association:
				already_linked = any(
					assoc.link_doctype == attached_to_doctype and assoc.link_name == attached_to_name
					for assoc in self.file_association
				)
				if not already_linked:
					self.append(
						"file_association",
						add_child_file_association(attached_to_doctype, attached_to_name),
					)
			else:
				self.append(
					"file_association",
					add_child_file_association(attached_to_doctype, attached_to_name),
				)

	def add_file_version(self, version_id):
		self.append(
			"versions",
			{
				"version": str(version_id),
				"user": frappe.session.user,
				"timestamp": get_datetime(),
			},
		)
		if not self.is_new():
			# File already exists in DB (filename-conflict path in write_file).
			# Frappe's save lifecycle won't persist this file's child tables,
			# so we insert the version record directly.
			frappe.get_doc(
				{
					"doctype": "File Version",
					"parent": self.name,
					"parenttype": "File",
					"parentfield": "versions",
					"version": str(version_id),
					"user": frappe.session.user,
					"timestamp": get_datetime(),
				}
			).insert(ignore_permissions=True)

	def remove_file_association(self, dt: str, dn: str) -> None:
		if len(self.file_association) <= 1:
			frappe.db.delete("File Association", {"parent": self.name})
			frappe.db.commit()
			self.delete()
			return
		to_remove = []
		for idx, row in enumerate(self.file_association):
			if row.link_doctype == dt and row.link_name == dn:
				to_remove.append(row)
				if row.link_doctype == self.attached_to_doctype and row.link_name == self.attached_to_name:  # type: ignore
					# calculate the index of the next file association in the list, looping to the start if already at the end
					next_idx = (idx + 1) % len(self.file_association)
					next_file_association = self.file_association[next_idx]
					self.attached_to_doctype = next_file_association.link_doctype
					self.attached_to_name = next_file_association.link_name
		for row in to_remove:
			self.remove(row)
		for idx, association in enumerate(self.file_association, start=1):
			association.idx = idx
		self.save()

	@frappe.whitelist()
	def get_content(self, encodings=None) -> bytes | str:
		"""
		HASH: f7df44ed14aa91afd05c17ab7d1cbad5876f6fd7
		REPO: https://github.com/frappe/frappe
		PATH: frappe/core/doctype/file/file.py
		METHOD: get_content
		"""
		if self.is_folder:
			frappe.throw(_("Cannot get file contents of a Folder"))

		self.validate_file_path()
		if self.get("content"):
			self._content = self.content
			if self.decode:  # type: ignore
				self._content = decode_file_content(self._content)
				self.decode = False
			# self.content = None # TODO: This needs to happen; make it happen somehow
			return self._content

		if self.file_url:
			self.validate_file_url()

		if self.file_url.startswith("/api/method/retrieve"):
			client = get_cloud_storage_client()
			file_object = client.get_object(Bucket=client.bucket, Key=self.s3_key)
			self._content = file_object.get("Body").read()
		elif self.file_url.startswith("http://") or self.file_url.startswith("https://"):
			self._content = urlopen(self.file_url).read()
		else:
			if not self.is_private:
				file_path = frappe.get_site_path("public", "files", self.file_name)
			else:
				file_path = frappe.get_site_path("private", "files", self.file_name)
			if encodings is None:
				encodings = FILE_ENCODING_OPTIONS
			with open(file_path, mode="rb") as f:
				self._content = f.read()
				# Only decode if not a binary file
				kind = filetype.guess(self._content)
				if not kind and not self._content.startswith(OLE_FILE_SIGNATURE):
					for encoding in encodings:
						try:
							self._content = self._content.decode(encoding)
							break
						except UnicodeDecodeError:
							continue
		return self._content

	def get_full_path(self):
		"""
		HASH: 1cf7d4fa1df024e36362b7fd8eeadd4e9e7ba998
		REPO: https://github.com/frappe/frappe
		PATH: frappe/core/doctype/file/file.py
		METHOD: get_full_path
		"""
		"""Return file path using the set file name."""

		file_path = self.file_url or self.file_name

		site_url = get_url()
		if "/files/" in file_path and file_path.startswith(site_url):
			file_path = file_path.split(site_url, 1)[1]

		if "/" not in file_path:
			if self.is_private:
				file_path = f"/private/files/{file_path}"
			else:
				file_path = f"/files/{file_path}"

		if file_path.startswith("/private/files/"):
			file_path = get_files_path(*file_path.split("/private/files/", 1)[1].split("/"), is_private=1)

		elif file_path.startswith("/files/"):
			file_path = get_files_path(*file_path.split("/files/", 1)[1].split("/"))

		elif file_path.startswith(URL_PREFIXES):
			pass

		elif not self.file_url:
			frappe.throw(_("There is some problem with the file url: {0}").format(file_path))

		if not is_safe_path(file_path):
			frappe.throw(_("Cannot access file path {0}").format(file_path))

		if os.path.sep in self.file_name:
			frappe.throw(_("File name cannot have {0}").format(os.path.sep))

		return file_path

	@frappe.whitelist()
	def get_pdf_preview(self):
		if self.is_folder:
			frappe.throw(_("Cannot get file contents of a Folder"))

		ext = self.file_name.split(".")[-1].lower()

		if self.file_url.startswith("/api/method/retrieve"):
			client = get_cloud_storage_client()
			ppt_s3_key = self.s3_key

			with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as temp_file:
				file_bytes = client.get_object(Bucket=client.bucket, Key=ppt_s3_key)["Body"].read()

				temp_file.write(file_bytes)
				temp_file.flush()

				file_path = Path(temp_file.name)

			return convert_to_pdf_base64(file_path)

		else:
			if not self.is_private:
				file_path = Path(frappe.get_site_path("public", "files", self.file_name))
			else:
				file_path = Path(frappe.get_site_path("private", "files", self.file_name))

			return convert_to_pdf_base64(file_path)


def convert_to_pdf_base64(file_path: Path):
	with tempfile.TemporaryDirectory() as tmpdir:
		tmpdir_path = Path(tmpdir)

		subprocess.run(
			[
				"libreoffice",
				"--headless",
				"--convert-to",
				"pdf",
				"--outdir",
				str(tmpdir_path),
				str(file_path),
			],
			check=True,
		)

		pdf_filename = file_path.with_suffix(".pdf").name
		pdf_path = tmpdir_path / pdf_filename

		with open(pdf_path, "rb") as f:
			pdf_bytes = f.read()
			return base64.b64encode(pdf_bytes).decode("utf-8")


def is_safe_path(path: str) -> bool:
	if path.startswith(URL_PREFIXES):
		return True

	basedir = frappe.get_site_path()
	# ref: https://docs.python.org/3/library/os.path.html#os.path.commonpath
	matchpath = os.path.abspath(path)
	basedir = os.path.abspath(basedir)

	return basedir == os.path.commonpath((basedir, matchpath))


@frappe.whitelist()
def get_sharing_link(docname: str, reset: str | bool | None = None) -> str:
	if isinstance(reset, str):
		reset = json.loads(reset)
	doc = frappe.get_doc("File", docname)
	if doc.is_private:
		frappe.has_permission(
			doctype="File", ptype="share", doc=doc, user=frappe.session.user, throw=True
		)
	if reset or not doc.sharing_link:
		doc.db_set("sharing_link", str(uuid.uuid4().int >> 64))
	return f"{get_url()}/api/method/share?key={doc.sharing_link}"


def strip_special_chars(file_name: str) -> str:
	regex = re.compile(r"[^\w\s_.()-]")
	return regex.sub("", file_name)


@frappe.whitelist()
def get_cloud_storage_client():
	validate_config()

	config: dict = frappe.conf.cloud_storage_settings
	session = Session(
		aws_access_key_id=config.get("access_key"),
		aws_secret_access_key=config.get("secret"),
		region_name=config.get("region"),
	)
	client = session.client(
		"s3", endpoint_url=config.get("endpoint_url"), config=Config(signature_version="s3v4")
	)
	client.bucket = config.get("bucket")
	client.folder = config.get("folder", None)
	client.expiration = config.get("expiration", 120)
	client.get_presigned_url = types.MethodType(get_presigned_url, client)
	client.get_sharing_url = types.MethodType(get_sharing_url, client)

	return client


def validate_config() -> None:
	config: dict = frappe.conf.cloud_storage_settings

	if not config:
		frappe.throw(
			msg=_("Please setup cloud storage settings in your site configuration file"),
			title=_("Cloud storage not configured"),
		)

	if not config.get("access_key"):
		frappe.throw(
			msg=_("Please setup access_key in your site configuration file"),
			title=_("Cloud storage access key not configured"),
		)

	if not config.get("secret"):
		frappe.throw(
			msg=_("Please setup secret in your site configuration file"),
			title=_("Cloud storage secret not configured"),
		)

	if not config.get("region"):
		frappe.throw(
			msg=_("Please setup region in your site configuration file"),
			title=_("Cloud storage region not configured"),
		)

	if not config.get("bucket"):
		frappe.throw(
			msg=_("Please setup bucket in your site configuration file"),
			title=_("Cloud storage bucket not configured"),
		)


def get_presigned_url(client, key: str):
	file = frappe.get_value("File", {"s3_key": key}, ["name", "is_private"], as_dict=True)
	if not file:
		raise DoesNotExistError(frappe._("The file you are looking for is not available"))
	expiration = client.expiration if file.is_private else None

	if file.is_private:
		file_doc = frappe.get_doc("File", file.name)
		frappe.has_permission(
			doctype="File", ptype="read", doc=file_doc, user=frappe.session.user, throw=True
		)

	return client.generate_presigned_url(
		ClientMethod="get_object",
		Params={"Bucket": client.bucket, "Key": key},
		ExpiresIn=expiration,
	)


def get_sharing_url(client, key: str) -> str:
	file = frappe.get_value("File", {"sharing_link": key}, ["name", "s3_key"], as_dict=True)
	if not file:
		raise DoesNotExistError(frappe._("The file you are looking for is not available"))

	return client.generate_presigned_url(
		ClientMethod="get_object", Params={"Bucket": client.bucket, "Key": file.s3_key}
	)


def upload_file(file: File) -> File:
	client = get_cloud_storage_client()
	# a File already in the bucket keeps its key: the upload is a new version of it
	path = file.s3_key or get_unique_file_path(file, client.folder)
	file.db_set("file_url", FILE_URL.format(path=path))
	content_type = file.content_type or from_buffer(file.content, mime=True)
	try:
		response = client.put_object(
			Body=file.content, Bucket=client.bucket, Key=path, ContentType=content_type
		)
	except Exception:
		# a File without its object would serve whatever else is stored under its key
		frappe.log_error("File Upload Error")
		frappe.throw(_("File Upload Failed. Please try again."))
	version_id = response.get("VersionId") or file.content_hash
	file.associate_files(file.attached_to_doctype, file.attached_to_name)
	if version_id:
		file.add_file_version(version_id)
	file.db_set("s3_key", path)
	return file


def get_unique_file_path(file: File, folder: str | None = None) -> str:
	"""
	Return a key for a new upload that no other File uses.

	write_file has already matched any File with the same content, so a taken key means
	different bytes under the same name: append the end of the content hash, as Frappe
	does for a name already on disk.
	"""
	path = get_file_path(file, folder)
	if key_in_use(path, file.name):
		file.file_name = get_file_name(file.file_name, file.content_hash and file.content_hash[-6:])
		path = get_file_path(file, folder)
	return path


def key_in_use(key: str, file_name: str | None = None) -> bool:
	return bool(
		frappe.get_all(
			"File",
			filters={"name": ["!=", file_name], "is_folder": 0},
			or_filters={"s3_key": key, "file_url": FILE_URL.format(path=key)},
			limit=1,
		)
	)


def get_file_path(file: File, folder: str | None = None) -> str:
	custom_storage_path_generator = frappe.get_hooks("cloud_storage_path_generator")

	if custom_storage_path_generator and len(custom_storage_path_generator) > 0:
		try:
			generator_fn = frappe.get_attr(custom_storage_path_generator[0])
			return generator_fn(file, folder)
		except Exception as e:
			frappe.log_error(f"Custom path generator failed: {str(e)}", "Cloud Storage Path Error")

	config = frappe.conf.get("cloud_storage_settings", {})
	if config.get("use_legacy_paths", True):
		return _legacy_get_file_path(file, folder)

	if folder:
		return f"{folder}/{file.file_name}"

	return file.file_name


def _legacy_get_file_path(file: File, folder: str | None = None) -> str:
	parent_doctype = file.attached_to_doctype or "No Doctype"

	attached_to_name = ""
	if file.attached_to_name:
		attached_to_name = file.attached_to_name.replace("#", "%23")

	fragments = [
		folder,
		parent_doctype,
		attached_to_name,
		file.file_name.replace("#", "%23"),
	]

	valid_fragments: list[str] = list(filter(None, fragments))
	path = "/".join(valid_fragments)
	return path


def get_file_content_hash(content, content_type):
	try:
		stripped_content = strip_exif_data(content, content_type)
		return get_content_hash(stripped_content)
	except UnidentifiedImageError:
		return get_content_hash(content)


@frappe.whitelist()
def write_file(file: File, remove_spaces_in_file_name: bool = True) -> File:
	if not frappe.conf.cloud_storage_settings or frappe.conf.cloud_storage_settings.get(
		"use_local", False
	):
		file.save_file_on_filesystem()
		return file

	if file.attached_to_doctype == "Data Import":
		file.save_file_on_filesystem()
		return file

	# if a hash-conflict is found, update the existing document with a new file association
	existing_file_hashes = frappe.get_all(
		"File",
		filters={"name": ["!=", file.name], "content_hash": file.content_hash},
		pluck="name",
	)

	if existing_file_hashes:
		file_doc: File = frappe.get_doc("File", existing_file_hashes[0])
		file_doc.associate_files(file.attached_to_doctype, file.attached_to_name)
		file_doc.save()
		return file_doc

	if remove_spaces_in_file_name:
		file.file_name = file.file_name.replace(" ", "_")

	file.file_name = strip_special_chars(file.file_name)

	# if the document already has a file with this name, upload a new version of that file instead
	existing_file_name = get_same_name_attachment(
		file.file_name, file.attached_to_doctype, file.attached_to_name, exclude=file.name
	)

	if existing_file_name:
		file_doc = frappe.get_doc("File", existing_file_name)
		file_doc.update(
			{
				"content": file.content,
				"content_hash": file.content_hash,
				"content_type": file.content_type,
			}
		)
		file_doc.associate_files(file.attached_to_doctype, file.attached_to_name)
		file_doc.flags.cloud_storage = True
		upload_file(file_doc)
		# record what the key now holds, so after_insert merges the File being inserted into it
		file_doc.db_set({"content_hash": file.content_hash, "file_size": file.file_size})
		return file_doc

	file.flags.cloud_storage = True
	return upload_file(file)


def get_same_name_attachment(
	file_name: str,
	attached_to_doctype: str | None,
	attached_to_name: str | None,
	exclude: str | None = None,
) -> str | None:
	"""
	Return the File with this name that is attached to the given document, if any.

	A file of the same name on another document is a different file, not a version of
	this one: it must not be matched, or the upload replaces that document's attachment.
	"""
	if not (attached_to_doctype and attached_to_name):
		return None

	File = frappe.qb.DocType("File")
	FileAssociation = frappe.qb.DocType("File Association")
	associated = (FileAssociation.link_doctype == attached_to_doctype) & (
		FileAssociation.link_name == attached_to_name
	)
	attached = (File.attached_to_doctype == attached_to_doctype) & (
		File.attached_to_name == attached_to_name
	)
	query = (
		frappe.qb.from_(File)
		.left_join(FileAssociation)
		.on(FileAssociation.parent == File.name)
		.select(File.name)
		.where(File.file_name == file_name)
		.where(File.is_folder == 0)
		.where(associated | attached)
		.orderby(File.creation)
		.limit(1)
	)
	if exclude:
		query = query.where(File.name != exclude)
	result = query.run(pluck=True)
	return result[0] if result else None


@frappe.whitelist()
def delete_file(file: File, **kwargs) -> File:
	if not frappe.conf.cloud_storage_settings or frappe.conf.cloud_storage_settings.get(
		"use_local", False
	):
		file.delete_file_from_filesystem()
		return file

	if file.is_folder:
		return file

	if file.file_url and "?key=" in file.file_url:
		key = file.file_url.split("?key=")[1]
		if key:
			client = get_cloud_storage_client()
			try:
				client.delete_object(Bucket=client.bucket, Key=key)
			except ClientError:
				frappe.throw(_("Access denied: Could not delete file"))
			except Exception as e:
				print(f"EXCEPTION: {e}")
				frappe.log_error(str(e), "Cloud Storage Error: Could not delete file")

	return file


@frappe.whitelist()
def validate_file_content(*args, **kwargs):
	matched_files = []
	files = frappe.request.files

	if "file" in files:
		file: FileStorage = files["file"]
		content_type = guess_type(file.filename)[0]

		# validate filename: only a file of the same name on the same document gets a new version
		file_name = strip_special_chars(file.filename.replace(" ", "_"))
		existing_files_by_name = []
		if get_same_name_attachment(file_name, frappe.form_dict.doctype, frappe.form_dict.docname):
			existing_files_by_name = [file_name]

		# validate content hash
		file.stream.seek(0)
		content = file.stream.read()
		content_hash = get_file_content_hash(content, content_type)

		existing_files_by_hash = frappe.get_all(
			"File", filters={"content_hash": content_hash}, pluck="file_name"
		)

		# if no files are found by name or hash, and if the file is an image, match against optimized content
		if not existing_files_by_hash and content_type.startswith("image/"):
			optimized_content = optimize_image(content, content_type)
			optimized_content_hash = get_file_content_hash(optimized_content, content_type)
			existing_files_by_hash = frappe.get_all(
				"File", filters={"content_hash": optimized_content_hash}, pluck="file_name"
			)

		# build a list of matched files
		matched_files = list(set(existing_files_by_name + existing_files_by_hash))

	return {
		"filename_exists": len(existing_files_by_name) > 0,
		"content_exists": len(existing_files_by_hash) > 0,
		"matched_files": matched_files,
	}


@frappe.whitelist(allow_guest=True)
def retrieve(key: str) -> None:
	if key:
		client = get_cloud_storage_client()
		signed_url = client.get_presigned_url(key)
		frappe.local.response["type"] = "redirect"
		frappe.local.response["location"] = signed_url

	frappe.local.response["body"] = "Key not found"


@frappe.whitelist(allow_guest=True)
def share(key: str) -> None:
	if key:
		client = get_cloud_storage_client()
		signed_url = client.get_sharing_url(key)
		frappe.local.response["type"] = "redirect"
		frappe.local.response["location"] = signed_url

	frappe.local.response["body"] = "Key not found"


@frappe.whitelist(methods=["DELETE", "POST"])
def remove_attach():
	"""
	HASH: 354843a7a42249f2bd1a96706a9ae70dedc610ff
	REPO: https://github.com/frappe/frappe
	PATH: frappe/desk/form/utils.py
	METHOD: remove_attach
	"""
	fid = frappe.form_dict.get("fid")
	dt = frappe.form_dict.get("dt")
	dn = frappe.form_dict.get("dn")
	if not all([fid, dt, dn]):
		return
	doc = frappe.get_doc("File", fid)
	doc.remove_file_association(dt, dn)


def add_child_file_association(attached_to_doctype, attached_to_name):
	return {
		"link_doctype": attached_to_doctype,
		"link_name": attached_to_name,
		"user": frappe.session.user,
		"timestamp": get_datetime(),
	}
