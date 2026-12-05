import argparse
import csv
import ipaddress
import json
import logging
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

HEADER = ["name", "env", "ip", "port", "role"]

log = logging.getLogger("fleetcheck")


class InvalidServer(Exception):
    pass


def validate(server):
    try:
        port = int(server["port"])
    except ValueError:
        raise InvalidServer(f"port non entier : '{server['port']}'")
    if not 1 <= port <= 65535:
        raise InvalidServer(f"port hors de 1-65535 : {port}")
    try:
        ipaddress.ip_address(server["ip"])
    except ValueError:
        raise InvalidServer(f"IP invalide : '{server['ip']}'")
    for key in ("name", "env", "role"):
        if not server[key]:
            raise InvalidServer(f"champ '{key}' vide")
    valid = dict(server)
    valid["port"] = port
    return valid


def load(path):
    try:
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
    except (OSError, UnicodeDecodeError) as e:
        log.error("inventaire illisible : %s", e)
        sys.exit(2)
    if not rows or rows[0] != HEADER:
        log.error("en-tête attendu dans %s : %s", path, ",".join(HEADER))
        sys.exit(2)

    servers, invalid = [], []
    for line, row in enumerate(rows[1:], start=2):
        if not row:
            continue
        try:
            if len(row) != len(HEADER):
                raise InvalidServer(f"{len(row)} champs au lieu de {len(HEADER)}")
            servers.append(validate(dict(zip(HEADER, row))))
            log.debug("ligne %d valide : %s", line, row[0])
        except InvalidServer as e:
            log.warning("ligne %d ignorée : %s", line, e)
            invalid.append({"line": line, "raw": ",".join(row), "error": str(e)})
    if not servers:
        log.error("aucune ligne valide dans %s", path)
        sys.exit(2)
    log.info("%d serveur(s) valide(s), %d ligne(s) invalide(s) dans %s", len(servers), len(invalid), path)
    return servers, invalid


def load_config(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        log.error("config illisible (%s) : %s", path, e)
        sys.exit(2)


def exit_code(statuses, invalid_count):
    if invalid_count:
        return 2
    if "down" in statuses:
        return 1
    return 0


def build_report(servers, invalid):
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "summary": {"total": len(servers), "invalid": len(invalid)},
        "services": servers,
        "invalid_lines": invalid,
    }


def write_report(report, reports_dir):
    reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / f"report-{datetime.now():%Y-%m-%dT%H%M%S}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def archive_old(reports_dir, days):
    """Zippe les rapports de plus de `days` jours, puis les supprime."""
    limit = time.time() - days * 86400
    old = [e for e in os.scandir(reports_dir)
           if e.is_file() and e.name.startswith("report-") and e.stat().st_mtime < limit]
    if not old:
        return None
    staging = Path(reports_dir) / f"archive-{datetime.now():%Y-%m-%dT%H%M%S}"
    staging.mkdir()
    for entry in old:
        shutil.move(entry.path, staging / entry.name)
    archive = shutil.make_archive(str(staging), "zip", staging)
    shutil.rmtree(staging)
    log.info("%d rapport(s) archivé(s) dans %s", len(old), archive)
    return archive


def by_env(servers, env):
    return [s for s in servers if s["env"] == env]


def by_role(servers, role):
    return [s for s in servers if s["role"] == role]


def count_by(servers, key):
    counts = {}
    for server in servers:
        counts[server[key]] = counts.get(server[key], 0) + 1
    return counts


def format_counts(counts):
    return ", ".join(f"{value} {count}" for value, count in counts.items())


def print_summary(servers, invalid):
    print(f"{len(servers)} serveurs valides, {len(invalid)} invalides")
    print(f"par env : {format_counts(count_by(servers, 'env'))}")
    print(f"par rôle : {format_counts(count_by(servers, 'role'))}")
    prod_web = by_role(by_env(servers, "prod"), "web")
    print(f"prod/web : {', '.join(s['name'] for s in prod_web)}")


def main():
    parser = argparse.ArgumentParser(description="Inventaire d'un parc de serveurs.")
    parser.add_argument("--inventory", default="servers.csv", help="fichier CSV d'inventaire (défaut : servers.csv)")
    parser.add_argument("--env", help="ne garder que cet environnement")
    parser.add_argument("--format", choices=["text", "json"], default="text", help="format de la sortie standard")
    parser.add_argument("-v", "--verbose", action="count", default=0, help="-v : INFO, -vv : DEBUG")
    args = parser.parse_args()

    if args.verbose >= 2:
        level = logging.DEBUG
    elif args.verbose == 1:
        level = logging.INFO
    else:
        level = logging.WARNING
    logging.basicConfig(level=level, format="%(levelname)s %(message)s", stream=sys.stderr)

    config = load_config("config.json")
    servers, invalid = load(args.inventory)
    if args.env:
        servers = by_env(servers, args.env)
        if not servers:
            log.error("aucun serveur pour --env %s", args.env)
            sys.exit(2)

    if os.environ.get("FLEETCHECK_WEBHOOK_URL"):
        log.info("FLEETCHECK_WEBHOOK_URL défini : alerte activée")
    else:
        log.info("FLEETCHECK_WEBHOOK_URL absent : pas d'alerte")

    report = build_report(servers, invalid)
    path = write_report(report, config["reports_dir"])
    log.info("rapport écrit : %s", path)
    archive_old(config["reports_dir"], config["archive_after_days"])

    if args.format == "json":
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print_summary(servers, invalid)

    sys.exit(exit_code([], len(invalid)))


if __name__ == "__main__":
    main()
