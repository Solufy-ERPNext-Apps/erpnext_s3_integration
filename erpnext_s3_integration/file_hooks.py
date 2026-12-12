import io
import mimetypes

import frappe
from frappe import _
from frappe.utils import cint
from unidecode import unidecode

S3_URL_PREFIX = "/s3/"

# Frappe and ERPNext open files of these DocTypes by local path.
LOCAL_STORAGE_DOCTYPES = (
	"Repost Item Valuation",
	"Bank Statement Import",
	"Chart of Accounts Importer",
	"Import Supplier Invoice",
	"Transaction Deletion Record",
)


def get_local_storage_doctypes(settings):
	configured = [row.document_type for row in settings.get("local_storage_doctypes") or []]
	return {*LOCAL_STORAGE_DOCTYPES, *configured}


def is_kept_on_disk(file_doc, settings):
	return file_doc.get("attached_to_doctype") in get_local_storage_doctypes(settings)


def write_file(file_doc_or_fname, content=None, content_type=None, is_private=0):
	"""`write_file` hook supporting both `File.save_file()` and `file_manager.save_file()`."""
	if isinstance(file_doc_or_fname, str):
		return _write_file_content(
			file_doc_or_fname,
			content,
			content_type=content_type,
			is_private=is_private,
		)
	return _write_file_doc(file_doc_or_fname)


def delete_file_data_content(file_doc, only_thumbnail=False):
	"""`delete_file_data_content` hook: delete the S3 object once no File record uses it."""
	file_url = file_doc.file_url or ""
	if not file_url.startswith(S3_URL_PREFIX):
		return file_doc.delete_file_from_filesystem(only_thumbnail=only_thumbnail)

	if only_thumbnail or not frappe.get_single("S3 Integration Settings").delete_from_s3_on_file_delete:
		return

	if frappe.db.exists("File", {"file_url": file_url, "name": ("!=", file_doc.name)}):
		return

	from erpnext_s3_integration.s3_client import S3Client

	s3_key = file_url.removeprefix(S3_URL_PREFIX)
	# A rolled-back insert has no commit to wait for.
	if file_doc.flags.new_file:
		S3Client().delete_object(s3_key)
	else:
		frappe.db.after_commit.add(lambda: S3Client().delete_object(s3_key))


def generate_s3_key(file_doc, settings):
	"""Reuse the key of an S3 file, mirror a local file's path, or build a new unguessable key."""
	file_url = file_doc.get("file_url") or ""
	if file_url.startswith(S3_URL_PREFIX):
		return file_url.removeprefix(S3_URL_PREFIX)

	folder_prefix = settings.get("folder_prefix") or ""
	if folder_prefix and not folder_prefix.endswith("/"):
		folder_prefix += "/"

	if file_url.startswith("/"):
		return f"{folder_prefix}{file_url.lstrip('/')}"

	file_name = unidecode(file_doc.file_name).replace(" ", "_") if file_doc.file_name else "unnamed_file"
	visibility = "private" if file_doc.is_private else "public"
	return f"{folder_prefix}{visibility}/{frappe.generate_hash(length=10)}-{file_name}"


def get_content_type(file_doc):
	return file_doc.get("content_type") or mimetypes.guess_type(file_doc.file_name or "")[0]


def _write_file_doc(file_doc):
	settings = frappe.get_single("S3 Integration Settings")
	if not settings.enable_attachments_s3 or is_kept_on_disk(file_doc, settings):
		return file_doc.save_file_on_filesystem()

	content = file_doc._content
	if isinstance(content, str):
		content = content.encode()
	file_doc._content = content
	file_doc.check_content()

	s3_key = generate_s3_key(file_doc, settings)
	_upload_to_s3(s3_key, content, get_content_type(file_doc), file_doc.is_private)
	file_doc.file_url = f"{S3_URL_PREFIX}{s3_key}"
	return {"file_name": file_doc.file_name, "file_url": file_doc.file_url}


def _write_file_content(fname, content, content_type=None, is_private=0):
	settings = frappe.get_single("S3 Integration Settings")
	if not settings.enable_attachments_s3:
		from frappe.utils.file_manager import save_file_on_filesystem

		return save_file_on_filesystem(fname, content, content_type=content_type, is_private=is_private)

	if content is None:
		content = b""
	elif isinstance(content, str):
		content = content.encode()

	resolved_type = content_type or mimetypes.guess_type(fname or "")[0]
	if content and (resolved_type == "application/pdf" or fname.lower().endswith(".pdf")):
		from frappe.utils.pdf import pdf_contains_js

		if pdf_contains_js(content):
			frappe.throw(_("This PDF cannot be uploaded as it contains unsafe content."))

	s3_key = generate_s3_key(frappe._dict({"file_name": fname, "is_private": cint(is_private)}), settings)
	_upload_to_s3(s3_key, content, resolved_type, is_private)
	return {"file_name": fname, "file_url": f"{S3_URL_PREFIX}{s3_key}"}


def _upload_to_s3(s3_key, content, content_type, is_private):
	from erpnext_s3_integration.s3_client import S3Client

	with io.BytesIO(content) as content_stream:
		S3Client().upload_fileobj(content_stream, s3_key, content_type, is_public=not cint(is_private))
