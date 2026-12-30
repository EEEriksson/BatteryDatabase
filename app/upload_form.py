"""Enforce per-file byte limits as multipart data arrives."""

import os
from contextlib import ExitStack
from io import RawIOBase
from tempfile import TemporaryFile

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from starlette.formparsers import MultiPartException, MultiPartParser

from app import upload_limits as limits


def check_size(field, size):
    maximum = limits.MAX_METADATA_BYTES if field == "metadata_file" else limits.MAX_DATA_BYTES
    if size > maximum:
        raise HTTPException(413, f"{field} exceeds the per-file limit of {maximum} bytes")


def check_stream(field, stream):
    """Also cover direct callers, including generated JSON headers."""
    check_size(field, stream.seek(0, os.SEEK_END))
    stream.seek(0)


class _BatchFile(RawIOBase):
    """One seekable slice of a shared temporary file.

    Multipart writes complete in order before any handler reads. A large batch
    therefore needs neither an open descriptor nor a RAM buffer per file.
    """

    def __init__(self, spool):
        self.spool = spool
        self.start = self.length = self.position = 0

    def write(self, data):
        if not self.length:
            self.start = self.spool.tell()
        written = self.spool.write(data)
        self.length += written
        self.position = self.length
        return written

    def seek(self, offset, whence=os.SEEK_SET):
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self.position, os.SEEK_END: self.length}[whence]
        if base + offset < 0:
            raise ValueError("Negative seek position")
        self.position = base + offset
        return self.position

    def read(self, size=-1):
        remaining = max(0, self.length - self.position)
        self.spool.seek(self.start + self.position)
        data = self.spool.read(remaining if size < 0 else min(remaining, size))
        self.position += len(data)
        return data


class _UploadParser(MultiPartParser):
    def __init__(self, request, resources, *, mat):
        super().__init__(request.headers, request.stream(), max_files=float("inf"),
                         max_fields=32, max_part_size=64 * 1024)
        self.mat = mat
        self.resources = resources
        self.seen = set()
        self.spool = None
        self.complete = False

    def on_headers_finished(self):
        super().on_headers_finished()
        self.part_size = 0
        field = self._current_part.field_name
        upload = self._current_part.file
        if upload is None:
            return
        if field != "data_file" and (self.mat or field != "metadata_file"):
            raise MultiPartException("Unexpected file field")
        if field in self.seen:
            if not self.mat:
                raise MultiPartException("Expected one header and one data file")
            # Keep Starlette's usual spool for single uploads. On a repeated
            # data_file, replace each additional empty spool with a slice.
            if self.spool is None:
                self.spool = self.resources.enter_context(TemporaryFile())
            upload.file.close()
            upload.file = _BatchFile(self.spool)
        else:
            # A disconnect or missing closing boundary can leave the last
            # file outside FormData, so it also needs request-scoped cleanup.
            self.resources.enter_context(upload.file)
        self.seen.add(field)

    def on_part_data(self, data, start, end):
        if self._current_part.file is not None:
            self.part_size += end - start
            check_size(self._current_part.field_name, self.part_size)
        super().on_part_data(data, start, end)

    def on_end(self):
        self.complete = True


class UploadRoute(APIRoute):
    """Populate the request's form cache before FastAPI binds File and Form."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def receive_upload(request: Request):
            mime = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if mime != "multipart/form-data":
                raise HTTPException(415, "Expected multipart/form-data")
            with ExitStack() as resources:
                parser = _UploadParser(request, resources, mat=self.path == "/upload-mat")
                try:
                    request._form = await parser.parse()
                except MultiPartException as exc:
                    raise HTTPException(400, exc.message) from exc
                if not parser.complete:
                    raise HTTPException(400, "Incomplete multipart upload")
                return await handler(request)

        return receive_upload
