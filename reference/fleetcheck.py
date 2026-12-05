import argparse
import csv
import ipaddress
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

HEADER = ["name", "env", "ip", "port", "role"]

SEVERITY = {"ok": 0, "degraded": 1, "down": 2}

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


def ping(ip, timeout_s):
    count = "-n" if platform.system() == "Windows" else "-c"
    try:
        result = subprocess.run(["ping", count, "1", ip], capture_output=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def check_health(session, url, config):
    """GET avec retry sur erreur réseau et 5xx, backoff doublé à chaque essai."""
    backoff = config["backoff_s"]
    for attempt in range(1, config["attempts"] + 1):
        try:
            response = session.get(url, timeout=config["timeout_s"])
        except requests.Timeout:
            result = {"http_status": None, "latency_s": None, "attempts": attempt, "error": "timeout"}
        except requests.ConnectionError:
            result = {"http_status": None, "latency_s": None, "attempts": attempt, "error": "connexion impossible"}
        else:
            result = {"http_status": response.status_code, "latency_s": round(response.elapsed.total_seconds(), 3),
                      "attempts": attempt, "error": None}
            if response.status_code < 500:
                return result
        log.debug("%s : essai %d en échec (%s)", url, attempt, result["error"] or result["http_status"])
        if attempt < config["attempts"]:
            time.sleep(backoff)
            backoff *= 2
    return result


def fetch_version(session, url, timeout_s):
    try:
        response = session.get(url, timeout=timeout_s)
        response.raise_for_status()
        return response.json()["version"]
    except (requests.RequestException, ValueError, KeyError) as e:
        log.warning("version illisible sur %s : %s", url, e)
        return None


def latest_release(session, url, token, timeout_s):
    headers = {"PRIVATE-TOKEN": token} if token else {}
    try:
        response = session.get(url, headers=headers, timeout=timeout_s)
        response.raise_for_status()
        return response.json()[0]["tag_name"].removeprefix("v")
    except (requests.RequestException, ValueError, KeyError, IndexError) as e:
        log.warning("dernière release inconnue (%s) : écart de version non évalué", e)
        return None


def check_service(server, session, config, latest):
    result = {**server, "status": "ok", "reasons": [], "ping": None, "health": None, "version": None}

    ping_ok = ping(server["ip"], config["ping_timeout_s"])
    result["ping"] = {"ok": ping_ok}
    if not ping_ok:
        result["status"] = "down"
        result["reasons"].append("ping KO")
        return result

    base_url = f"http://{server['ip']}:{server['port']}"
    health = check_health(session, f"{base_url}/health", config)
    result["health"] = health
    tries = f"après {health['attempts']} essai(s)"
    if health["error"]:
        result["status"] = "down"
        result["reasons"].append(f"{health['error']} {tries}")
        return result
    if not 200 <= health["http_status"] < 300:
        result["status"] = "down"
        result["reasons"].append(f"HTTP {health['http_status']} {tries}")
        return result
    if health["latency_s"] > config["degraded_s"]:
        result["status"] = "degraded"
        result["reasons"].append(f"latence {health['latency_s']:.2f} s > {config['degraded_s']} s")

    value = fetch_version(session, f"{base_url}/version", config["timeout_s"])
    drift = None
    if value is not None and latest is not None and server["env"] in config["drift_envs"]:
        drift = value.removeprefix("v") != latest
        if drift:
            result["status"] = "degraded"
            result["reasons"].append(f"version {value} ≠ {latest}")
    result["version"] = {"value": value, "drift": drift}
    return result


def global_status(statuses):
    return max(statuses, key=SEVERITY.__getitem__, default="ok")


def exit_code(statuses, invalid_count):
    if invalid_count:
        return 2
    if "down" in statuses:
        return 1
    return 0


def build_report(services, invalid, inventory, env, latest, status, code):
    counts = {s: sum(1 for r in services if r["status"] == s) for s in ("ok", "degraded", "down")}
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "inventory": str(inventory),
        "env": env,
        "latest_release": latest,
        "summary": {"status": status, "exit_code": code, "total": len(services), **counts,
                    "invalid": len(invalid)},
        "services": services,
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


def send_alert(session, webhook_url, report):
    down = [s for s in report["services"] if s["status"] == "down"]
    content = f"fleetcheck : {len(down)} service(s) down\n" + "\n".join(
        f"- {s['name']} ({s['env']}) : {', '.join(s['reasons'])}" for s in down)
    try:
        session.post(webhook_url, json={"content": content}, timeout=5).raise_for_status()
        log.info("alerte envoyée")
    except requests.RequestException as e:
        log.warning("échec de l'envoi de l'alerte : %s", type(e).__name__)


def by_env(servers, env):
    return [s for s in servers if s["env"] == env]


def as_text(report):
    lines = [f"{s['status']:<9} {s['name']:<12} {s['env']:<8} {', '.join(s['reasons'])}".rstrip()
             for s in report["services"]]
    lines += [f"invalide  ligne {i['line']} : {i['error']}" for i in report["invalid_lines"]]
    sm = report["summary"]
    lines.append(f"\n{sm['status'].upper()} : {sm['ok']} ok, {sm['degraded']} degraded, {sm['down']} down, "
                 f"{sm['invalid']} invalide(s)")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Contrôle de santé d'un parc de serveurs.")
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

    session = requests.Session()
    latest = latest_release(session, config["releases_url"], os.environ.get("FLEETCHECK_GITLAB_TOKEN"),
                            config["timeout_s"])
    results = []
    for server in servers:
        result = check_service(server, session, config, latest)
        level = logging.INFO if result["status"] == "ok" else logging.WARNING
        log.log(level, "%s : %s", server["name"], " ".join([result["status"], *result["reasons"]]))
        results.append(result)

    statuses = [r["status"] for r in results]
    status = global_status(statuses)
    code = exit_code(statuses, len(invalid))
    report = build_report(results, invalid, args.inventory, args.env, latest, status, code)
    path = write_report(report, config["reports_dir"])
    log.info("rapport écrit : %s", path)
    archive_old(config["reports_dir"], config["archive_after_days"])

    if status == "down":
        webhook_url = os.environ.get("FLEETCHECK_WEBHOOK_URL")
        if webhook_url:
            send_alert(session, webhook_url, report)
        else:
            log.info("FLEETCHECK_WEBHOOK_URL absent : pas d'alerte")

    if args.format == "json":
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(as_text(report))

    sys.exit(code)


if __name__ == "__main__":
    main()
