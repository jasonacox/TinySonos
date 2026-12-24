FROM python:3.10-alpine
WORKDIR /app
COPY requirements.txt .
RUN pip3 install --no-cache-dir -r requirements.txt
COPY . .
# For what TinySonos remembers. Writable for any user, because containers run with --user.
RUN mkdir -p /data && chmod 1777 /data
ENV TINYSONOS_CONTAINER=1
CMD ["python3", "server.py"]
EXPOSE 8001
EXPOSE 54000 
EXPOSE 1900/udp