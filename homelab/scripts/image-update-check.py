#!/usr/bin/env python3
"""image-update-check.py -- weekly email listing container images Watchtower skips that are out of date.

Installed on the host at ~/.local/bin/image-update-check.py, run from cron:
  15 8 * * 1       /home/mike/.local/bin/image-update-check.py
Not yet brought under Ansible management -- copy it into place by hand for now,
same as the rest of homelab/scripts/ until host provisioning covers it too.

Added 2026-12-28. Watchtower runs with --label-enable, so databases, the socket proxies,
Minecraft, Duplicati and the dev stack are never updated by it, and nothing said when they
fell behind. This only LOOKS: it never pulls an image or touches a container.

How: for each running container without watchtower.enable=true (plus those in TRACK), compare
the digest it is running with the digest the registry serves now. A pinned version tag never
shows a newer version, so TRACK maps it to the moving tag of the same line.

No email when everything is current. An image that cannot be checked is reported too, so the
check cannot quietly stop working. A week with old images repeats the email until they are updated.

Mail goes out with Watchtower's own WATCHTOWER_NOTIFICATION_URL from ~/watchtower/.env
(mode 0600, never in this repo): one place to change on a password rotation.

  --dry-run      print the report, send nothing
  --test-email   send the report even if everything is current

Log: ~/image-update-check.log -- one line per run.
"""
import json
import re
import smtplib
import socket
import ssl
import subprocess
import sys
import time
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

DOCKER = "/usr/bin/docker"
ENV_FILE = Path("/home/mike/watchtower/.env")
LOG = Path("/home/mike/image-update-check.log")
LABEL = "com.centurylinklabs.watchtower.enable"

# Pinned tags -> the moving tag to compare with. Patch releases only for Postgres: a new major
# needs a dump and restore, so it is never suggested here.
TRACK = [
    (re.compile(r"^postgres:(\d+)\.\d+-(\w+)$"), r"postgres:\1-\2"),
    (re.compile(r"^nickfedor/watchtower:.+$"), "nickfedor/watchtower:latest"),
]

# A name without "/" is either a Docker Hub official image or one built on this host. Only these
# are looked up; asking Docker Hub about the rest would send it the names of private projects.
OFFICIAL = {"adminer", "alpine", "caddy", "debian", "httpd", "mariadb", "mongo", "mysql",
            "nginx", "node", "postgres", "python", "redis", "traefik", "ubuntu", "valkey"}


def docker(*args, timeout=60):
    r = subprocess.run([DOCKER, *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        lines = r.stderr.strip().splitlines()
        raise RuntimeError(lines[-1] if lines else f"docker exited {r.returncode}")
    return r.stdout


def with_tag(image):
    image = image.split("@", 1)[0]
    return image if ":" in image.rsplit("/", 1)[-1] else image + ":latest"


def tracked(image):
    for pattern, target in TRACK:
        if pattern.match(image):
            return pattern.sub(target, image)
    return None


def running_containers():
    ids = docker("ps", "-q", "--no-trunc").split()
    if not ids:
        raise RuntimeError("docker lists no running containers")
    return json.loads(docker("inspect", *ids))


def local_digests(image_id):
    info = json.loads(docker("image", "inspect", image_id))[0]
    return {d.split("@", 1)[1] for d in info.get("RepoDigests") or [] if "@" in d}


def registry_digest(ref, attempts=3, pause=10):
    for n in range(attempts):
        try:
            out = docker("buildx", "imagetools", "inspect", ref,
                         "--format", "{{.Manifest.Digest}}").strip()
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", out):
                raise RuntimeError("the registry gave no digest")
            return out
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            error = e
            if n + 1 < attempts:
                time.sleep(pause)
    raise RuntimeError(str(error))


def check():
    """-> (stale, failed, current, local): the first two are lists of (names, image, detail)."""
    groups, local = {}, set()
    for c in running_containers():
        image = with_tag(c["Config"]["Image"])
        managed = (c["Config"].get("Labels") or {}).get(LABEL) == "true"
        if managed and not tracked(image):
            continue  # Watchtower's job
        if "/" not in image and image.split(":")[0] not in OFFICIAL:
            local.add(image)
            continue
        groups.setdefault((image, c["Image"]), []).append(c["Name"].lstrip("/"))

    stale, failed, current, seen = [], [], [], {}
    for (image, image_id), names in sorted(groups.items()):
        names = ", ".join(sorted(names))
        ref = tracked(image) or image
        try:
            have = local_digests(image_id)
            if not have:
                raise RuntimeError("the running image has no registry digest")
            if ref not in seen:
                seen[ref] = registry_digest(ref)
        except (RuntimeError, subprocess.TimeoutExpired) as e:
            failed.append((names, image, str(e)[:200]))
            continue
        if seen[ref] in have:
            current.append(image)
        elif ref != image:
            stale.append((names, image, f"{ref} has moved on; look for a newer version or a rebuild"))
        else:
            stale.append((names, image, "a newer build of this tag is out"))
    return stale, failed, current, sorted(local)


def report(stale, failed, current, local, name_local=False):
    out = []
    if stale:
        out.append("Out of date (Watchtower does not update these):\n")
        out += [f"  {image}\n    used by: {names}\n    {why}\n" for names, image, why in stale]
    if failed:
        out.append("Could not be checked:\n")
        out += [f"  {image}\n    used by: {names}\n    {why}\n" for names, image, why in failed]
    if not stale and not failed:
        out.append("Everything Watchtower skips is up to date.\n")
    out.append(f"Up to date: {len(current)} image(s).")
    if local:
        names = f": {', '.join(local)}" if name_local else " (--dry-run names them)"
        out.append(f"Built on this host, so not checked: {len(local)} image(s){names}.")
    out.append("\nNothing was changed. Sent by ~/.local/bin/image-update-check.py")
    return "\n".join(out)


def mail_settings():
    for line in ENV_FILE.read_text().splitlines():
        if line.startswith("WATCHTOWER_NOTIFICATION_URL="):
            url = urlsplit(line.split("=", 1)[1].strip().strip("'\""))
            break
    else:
        raise RuntimeError(f"no WATCHTOWER_NOTIFICATION_URL in {ENV_FILE}")
    q = {k.lower(): v[0] for k, v in parse_qs(url.query).items()}
    user = unquote(url.username or "")
    sender = q.get("fromaddress") or q.get("from") or user
    to = q.get("toaddresses") or q.get("to") or ""
    if url.scheme != "smtp" or not (url.hostname and user and url.password and to):
        raise RuntimeError("WATCHTOWER_NOTIFICATION_URL is not a complete smtp:// URL")
    return url.hostname, url.port or 587, user, unquote(url.password), sender, to


def send(subject, body):
    host, port, user, password, sender, to = mail_settings()
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, to
    msg.set_content(body)
    tls = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=30, context=tls)
    else:
        server = smtplib.SMTP(host, port, timeout=30)
    with server:
        if port != 465:
            server.starttls(context=tls)
        server.login(user, password)
        server.send_message(msg)


def log(line):
    with LOG.open("a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {line}\n")


def main(argv):
    if set(argv) - {"--dry-run", "--test-email"}:
        print(__doc__)
        return 2
    stale, failed = [], []
    try:
        stale, failed, current, local = check()
        body = report(stale, failed, current, local, name_local="--dry-run" in argv)
        summary = f"{len(stale)} out of date, {len(failed)} not checked, {len(current)} current"
    except Exception as e:  # docker down, or a bug: say so rather than go quiet
        failed = [("-", "-", "")]
        summary = f"the check itself failed: {type(e).__name__}: {str(e)[:200]}"
        body = summary
    if "--dry-run" in argv:
        print(body)
        return 0
    if stale or failed or "--test-email" in argv:
        count = f"{len(stale)} image(s) out of date" if stale else (
            "some images could not be checked" if failed else "all up to date (test)")
        try:
            send(f"[{socket.gethostname()}] {count}", body)
        except Exception as e:  # type only: an SMTP error text can carry the address
            log(f"FAILED  {summary}; email not sent ({type(e).__name__})")
            return 1
        log(f"EMAILED  {summary}")
    else:
        log(f"OK  {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
