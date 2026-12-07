ARG BUILD_FROM
FROM $BUILD_FROM

# Install system dependencies
RUN apk add --no-cache \
    samba \
    samba-common-tools \
    python3 \
    py3-pip \
    util-linux \
    blkid \
    e2fsprogs \
    psmisc \
    lsof \
    file \
    ntfs-3g \
    ntfs-3g-progs \
    exfatprogs \
    dosfstools \
    parted \
    bash \
    curl \
    jq \
    avahi \
    avahi-tools \
    dbus \
    rsync \
    smartmontools \
    openssh-client-common

# hd-idle for optional HDD spindown (hdd_idle_seconds).
# Kept in a separate, NON-FATAL step so the add-on still builds even if the
# package is missing in the base image's repositories. The runtime checks
# `command -v hd-idle` and simply disables the feature if it's absent.
RUN apk add --no-cache hd-idle \
    || apk add --no-cache hd-idle --repository=https://dl-cdn.alpinelinux.org/alpine/edge/community \
    || echo "WARNING: hd-idle unavailable in repos — HDD spindown will be disabled at runtime"

# restic + rclone for external backups (Hetzner, S3, B2, SFTP, WebDAV, ...).
# Non-fatal like hd-idle: without them the add-on still works, the Backup tab
# then says which tool is missing.
RUN apk add --no-cache restic rclone \
    || echo "WARNING: restic/rclone unavailable - external backups will be disabled at runtime"

# Install Python packages (psutil unpinned: armv7 only has a prebuilt wheel for some versions)
RUN pip3 install --break-system-packages flask==3.1.3 werkzeug==3.1.9 jinja2==3.1.6 itsdangerous==2.2.0 click==8.5.1 markupsafe==3.0.4 blinker==1.9.0 psutil waitress==3.0.2
# WebDAV (webdav_enabled): WsgiDAV ohne seine Abhaengigkeiten passlib/bcrypt - die braucht nur seine
# htpasswd-Anmeldung, Simple NAS meldet gegen die Samba-Benutzer an. Jinja2 kommt mit Flask.
RUN pip3 install --break-system-packages --no-deps wsgidav==4.3.5 defusedxml==0.7.1 json5==0.17.3
# FTP (ftp_enabled) fuer Geraete, die nur FTP koennen; asyncore/asynchat fehlen seit Python 3.12
RUN pip3 install --break-system-packages --no-deps pyftpdlib==2.2.0 pyasyncore==1.0.5 pyasynchat==1.0.5

# Install wsdd (WS-Discovery for Windows 10+, MIT) from GitHub, pinned to one commit (christgau/wsdd
# master of 2026-12-07, wsdd 0.9 plus later fixes) and checked against its sha256
RUN curl -sSL https://raw.githubusercontent.com/christgau/wsdd/5b9211154abe74ddc00f24d76b494596bed45a35/src/wsdd.py \
    -o /usr/local/bin/wsdd \
    && echo "de304de201cc930685f8aa42ccb1ef34744441994d8d765c6b82bd5ab356b220  /usr/local/bin/wsdd" | sha256sum -c - \
    && chmod +x /usr/local/bin/wsdd

# Create required directories
RUN mkdir -p /etc/samba /var/log/samba /var/run/samba /data/shares /data/mounts \
    /var/run/dbus /var/run/avahi-daemon /etc/avahi/services

# Avahi config: allow running in container without chroot.
# run.sh restricts it to the LAN interface and publishes _smb._tcp with the configured port.
RUN sed -i 's/#enable-dbus=yes/enable-dbus=yes/' /etc/avahi/avahi-daemon.conf 2>/dev/null || true

# Copy application files and set permissions
COPY app/ /app/
COPY run.sh /run.sh
RUN chmod +x /run.sh /app/mount_helper.sh

WORKDIR /app
CMD ["/run.sh"]
