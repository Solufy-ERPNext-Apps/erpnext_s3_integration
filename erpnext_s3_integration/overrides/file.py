import frappe
from frappe.core.doctype.file.file import File
from frappe.utils import cint

from erpnext_s3_integration.file_hooks import S3_URL_PREFIX, is_kept_on_disk


class CustomFile(File):
	def before_insert(self):
		# `file_manager.save_file()` uploads via `write_file` first and inserts File with `/s3/` + `content_hash`.
		# Skip re-downloading and re-uploading the already-stored S3 object during insert.
		preuploaded_s3 = bool(
			self.file_url
			and self.file_url.startswith("/s3/")
			and not self.get("content")
			and self.content_hash
			and not self.flags.copy_from_existing_file
		)
		if preuploaded_s3:
			self.move_to_disk_if_kept()
			self.flags.copy_from_existing_file = True
			try:
				super().before_insert()
			finally:
				self.flags.pop("copy_from_existing_file", None)
			self.flags.new_file = True
			frappe.db.after_rollback.add(self.on_rollback)
			self.validate_duplicate_entry()
			return

		super().before_insert()

	def move_to_disk_if_kept(self):
		"""`file_manager.save_file()` gives `write_file` no DocType, so move kept files to disk here."""
		if not is_kept_on_disk(self, frappe.get_single("S3 Integration Settings")):
			return

		from erpnext_s3_integration.s3_client import S3Client

		s3_client = S3Client()
		s3_url = self.file_url
		s3_key = s3_url.removeprefix(S3_URL_PREFIX)
		self._content = s3_client.download_as_stream(s3_key).read()
		self.save_file_on_filesystem()
		if not frappe.db.exists("File", {"file_url": s3_url}):
			s3_client.delete_object(s3_key)

	def get_content(self, encodings=None) -> bytes | str:
		if self.file_url and self.file_url.startswith("/s3/"):
			if self.get("content"):
				self._content = self.content
				if getattr(self, "decode", False):
					from frappe.core.api.file import decode_file_content

					self._content = decode_file_content(self._content)
					self.decode = False
				return self._content

			from erpnext_s3_integration.s3_client import S3Client

			s3_key = self.file_url.replace("/s3/", "", 1)
			s3_client = S3Client()

			stream = s3_client.download_as_stream(s3_key)
			self._content = stream.read()

			# looping will not result in slowdown, as the content is usually utf-8 or utf-8-sig
			# encoded so the first iteration will be enough most of the time
			if encodings is None:
				from frappe.core.doctype.file.file import FILE_ENCODING_OPTIONS

				encodings = FILE_ENCODING_OPTIONS

			for encoding in encodings:
				try:
					# read file with proper encoding if text
					self._content = self._content.decode(encoding)
					break
				except UnicodeDecodeError:
					# for .png, .jpg, etc
					continue

			return self._content

		return super().get_content(encodings)

	def get_full_path(self):
		if self.file_url and self.file_url.startswith("/s3/"):
			return self.file_url
		return super().get_full_path()

	def validate_file_path(self):
		if self.file_url and self.file_url.startswith("/s3/"):
			return
		super().validate_file_path()

	def validate_file_url(self):
		if self.file_url and self.file_url.startswith("/s3/"):
			return
		super().validate_file_url()

	def exists_on_disk(self):
		if self.file_url and self.file_url.startswith("/s3/"):
			return True
		return super().exists_on_disk()

	def validate_file_on_disk(self):
		if self.file_url and self.file_url.startswith("/s3/"):
			return True
		return super().validate_file_on_disk()

	def handle_is_private_changed(self):
		if not (self.file_url and self.file_url.startswith("/s3/")):
			return super().handle_is_private_changed()

		from frappe.core.doctype.file.utils import update_existing_file_docs

		from erpnext_s3_integration.s3_client import S3Client

		s3_key = self.file_url.replace("/s3/", "", 1)
		is_public = not cint(self.is_private)
		s3_client = S3Client()
		s3_client.set_object_acl(s3_key, is_public)
		frappe.db.after_rollback.add(lambda: s3_client.set_object_acl(s3_key, not is_public))
		update_existing_file_docs(self)

	def generate_content_hash(self):
		if self.file_url and self.file_url.startswith("/s3/"):
			return
		super().generate_content_hash()
