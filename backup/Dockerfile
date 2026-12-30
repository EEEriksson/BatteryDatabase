# Use the same two runtime images as the app and database. No package downloads.
FROM python:3.11-slim AS python
FROM postgres:16
COPY --from=python /usr/local/bin/python3.11 /usr/local/bin/python3
COPY --from=python /usr/local/lib/libpython3.11.so.1.0 /usr/local/lib/
COPY --from=python /usr/local/lib/python3.11 /usr/local/lib/python3.11
COPY backup.py /opt/backup.py
RUN python3 -IB /opt/backup.py --help
HEALTHCHECK --interval=1m --timeout=10s --start-period=5m --retries=2 \
    CMD ["python3", "-IB", "/opt/backup.py", "health"]
ENTRYPOINT ["python3", "-IBu", "/opt/backup.py"]
CMD ["schedule"]
