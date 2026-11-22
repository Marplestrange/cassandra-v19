#!/usr/bin/env python3
# ══════════════════════════════════════════════════════════════════════════════
# TITRE      : CASSANDRA — Sensorium v6
# LICENCE    : AGPL-3.0
# AUTEUR     : Atek Drisse
# GIT        : github.com/Marplestrange
# MAIL       : marplestrange@cassandra.center
# MODULE     : sensorium
# ZONE       : CN
# VERSION CN : 0.4.2  #4ae611
# VERSION EC : néant
# EC LIÉES   : néant
# RÔLE       : CASSANDRA — Sensorium v6.1 ===================================================================== Optimisations appliquées (6 majeures) :   [O1] _fp_available()  → lru_cache(maxsize=1) — élimine les stat() répétés   [O2] _read_meminfo()  → l
# MÉTHODE    : à compléter par l'auteur (comment le fichier s'y prend)
# ══════════════════════════════════════════════════════════════════════════════
# ▼▼▼ BORNE CN version=0.4.2 empreinte=4ae611 ▼▼▼
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Drisse ATEK
"""
CASSANDRA — Sensorium v6.1
=====================================================================
Optimisations appliquées (6 majeures) :
  [O1] _fp_available()  → lru_cache(maxsize=1) — élimine les stat() répétés
  [O2] _read_meminfo()  → lecture unique /proc/meminfo partagée par get_ram()+get_swap()
  [O3] save_many()      → executemany() + suppression BEGIN EXCLUSIVE (WAL suffit)
  [O4] collect_sysctl_security() → un seul appel sysctl batch au lieu de 10
  [O5] detect_diff()    → record_change() groupés en une seule transaction
  [O6] KnowledgeCollector.run() → ThreadPoolExecutor pour la collecte initiale et full
       + double-checked locking sur _fp_load_params() pour la thread-safety

Corrections FastPanel 2 (v6.1) :
  [FP1] Source primaire : CLI mogwai (/usr/local/bin/mogwai) — officiel, toujours exact
  [FP2] API corrigée : /api/users, /api/sites/list, /api/dns/domains (pas /fastpanel/api/...)
  [FP3] Auth API : Bearer JWT via POST /login (pas api_token statique)
  [FP4] Suppression des requêtes MySQL sur tables inexistantes (user, domain, ftp_account…)
  [FP5] Stats temps-réel : /proc direct (FP2 ne stocke pas ses stats dans MySQL)
  [FP6] FTP : scan proftpd/vsftpd + /etc/proftpd/passwd ou mogwai
  [FP7] Crons : /var/spool/cron/crontabs/<user> par utilisateur FP2 détecté
  [FP8] Détection port panel FP2 depuis nginx config (8888 par défaut)
"""

import os
import sys
import json
import sqlite3
import subprocess
import re
import socket
import time
import hashlib
import configparser
import shlex
import threading
import atexit
import signal
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED   # PERF[O6]
from functools import lru_cache                                    # PERF[O1]
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections import defaultdict
from typing import Dict, List, Any, Optional, Tuple
from http.server import HTTPServer, BaseHTTPRequestHandler
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))          # le chargeur des points est un voisin du démon
import CN_points_sensorium as _points_sensorium
import CN_releves_machine as _releves

# ============================================================
# CONFIGURATION
# ============================================================
# Les courbes que le collecteur sait rendre (GET_SERIES) : clé -> (table, colonne, genre). Une liste fermée : aucune colonne ne vient de la requête.
_SERIES_AUTORISEES = {
    "cpu": ("metrics_realtime", "cpu_pct", "jauge"), "ram": ("metrics_realtime", "ram_pct", "jauge"), "swap": ("metrics_realtime", "swap_pct", "jauge"),
    "disk": ("metrics_realtime", "disk_pct", "jauge"), "load1": ("metrics_realtime", "load_1m", "jauge"), "disk_free": ("metrics_realtime", "disk_free_gb", "jauge"),
    "ram_used": ("metrics_realtime", "ram_used_gb", "jauge"), "sante": ("health_scores", "score", "jauge"), "oom": ("oom_events", "ts", "compteur"),
}
DB_PATH = os.environ.get("SENSORIUM_DB") or "/var/lib/cassandra/cassandra.db"
# Socket dans /run (tmpfs, non nettoyé, hors /tmp world-traversable) + perms root-only.
SOCKET_PATH = os.environ.get("SENSORIUM_SOCKET") or "/run/cassandra/knowledge.sock"
# Deux marqueurs que la V18 posait en dur et que la V19 range ailleurs : le service (CN_sensorium.service.in) les pointe vers les dossiers
# de la V19. Défauts = anciens emplacements. Ni l'un ni l'autre n'a de producteur dans la V19 tant que la copie hors site et le socle de
# pare-feu n'y sont pas portés : absents, le Sensorium dit « aucune copie hors machine » et ne vérifie pas le socle.
_HORSSITE_OK = os.environ.get("SENSORIUM_HORSSITE_OK") or "/var/lib/cassandra/horssite.ok"
_PAREFEU_SOCLE = os.environ.get("SENSORIUM_PAREFEU_SOCLE") or "/etc/cassandra/parefeu-socle.conf"
PROMETHEUS_PORT = 9103
PROMETHEUS_ENABLED = False
SCAN_PATHS = [
    "/var/www", "/var/www/html", "/var/www/fastuser/data/www",
    "/home", "/opt", "/usr/share",
    "/etc/nginx/sites-enabled", "/etc/nginx/sites-available",
    "/etc/apache2/sites-enabled", "/etc/apache2/sites-available"
]

# Les CMS se reconnaissent dans points/EC_sys_formes.py (opérations cms_marqueurs et cms_site) ; la lecture des racines est dans collect_cms_sites.

SAFE_IDENTIFIER_RE = re.compile(r'^[a-zA-Z0-9_\-]{1,64}$')

SOCKET_ALLOWED_ENTITIES = {
    "active_sessions", "open_ports", "ssl_certificates", "rclone_remotes",
    "tailscale_peers", "fail2ban_banned_ips", "oom_events", "failed_units",
    "web_sites", "cms_sites", "docker_containers", "network_hosts", "system_services",
    "fastpanel_domains", "fastpanel_users", "fastpanel_php_versions",
    "vpn_connections", "tunnels", "disk_smart", "redis_stats", "phpfpm_pools",
    "health_scores", "databases", "cron_jobs", "ssh_sessions", "firewall_rules",
    "nfs_exports", "nfs_mounts", "rclone_mounts", "system_mounts", "backup_runs",
    "dns_servers", "dns_zones", "sysctl_security", "package_versions", "email_accounts",
    "fastpanel_databases", "fastpanel_mail_accounts", "fastpanel_ftp_accounts",
    "fastpanel_backups", "fastpanel_dns_records", "fastpanel_crons",
    "fastpanel_services", "fastpanel_stats",
    "fp_server_stat", "fp_process_stat", "fp_disk_stat", "fp_net_stat",
    "reverse_proxies", "ssh_logins", "hardware_state", "logiciels"
}

SECURITY_SYSCTL = {
    "kernel.kptr_restrict": {"recommended": "2", "critical": "0", "accepted": ["1", "2"], "description": "Restriction des pointeurs kernel"},
    "kernel.dmesg_restrict": {"recommended": "1", "critical": "0", "description": "Restriction d'accès à dmesg"},
    "kernel.randomize_va_space": {"recommended": "2", "critical": "0", "description": "ASLR"},
    # 2 = mode souple : le strict (1) casse Tailscale et Docker ; le souple protège quand même de l'usurpation.
    "net.ipv4.conf.all.rp_filter": {"recommended": "2", "critical": "0", "accepted": ["1", "2"], "description": "Protection anti-spoofing"},
    "net.ipv4.tcp_syncookies": {"recommended": "1", "critical": "0", "description": "Protection contre SYN flood"},
    "net.ipv4.conf.all.accept_redirects": {"recommended": "0", "critical": "1", "description": "Acceptation des redirections ICMP"},
    "fs.protected_symlinks": {"recommended": "1", "critical": "0", "description": "Protection des liens symboliques"},
    "fs.protected_hardlinks": {"recommended": "1", "critical": "0", "description": "Protection des hardlinks"},
    "fs.protected_fifos": {"recommended": "1", "critical": "0", "accepted": ["1", "2"], "description": "Protection des FIFOs"},
    "fs.protected_regular": {"recommended": "1", "critical": "0", "accepted": ["1", "2"], "description": "Protection des fichiers réguliers"},
}

# ============================================================
# BASE DE DONNÉES
# ============================================================
def get_conn():
    _d = Path(DB_PATH).parent
    _d.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    try:
        os.chmod(_d, 0o700)          # dossier root-only (données sensibles : mail/ftp/ssh…)
        os.chmod(DB_PATH, 0o600)     # base root-only (le dossier 700 couvre déjà -wal/-shm)
    except Exception:
        pass
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.row_factory = sqlite3.Row
    return conn

def init_all_tables():
    conn = get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS metrics_realtime (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, cpu_pct REAL, ram_pct REAL, disk_pct REAL, swap_pct REAL,
            ram_total_gb REAL, ram_used_gb REAL, ram_free_gb REAL,
            ram_buffers_gb REAL, ram_cached_gb REAL,
            swap_total_gb REAL, swap_used_gb REAL, swap_free_gb REAL,
            disk_total_gb REAL, disk_used_gb REAL, disk_free_gb REAL,
            load_1m REAL, load_5m REAL, load_15m REAL,
            top_processes TEXT, services TEXT, alerts TEXT
        );
        CREATE TABLE IF NOT EXISTS web_sites (id INTEGER PRIMARY KEY AUTOINCREMENT, domain TEXT UNIQUE, document_root TEXT, owner TEXT, php_version TEXT, ssl_enabled INTEGER, config_file TEXT, server_type TEXT, status TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS cms_sites (id INTEGER PRIMARY KEY AUTOINCREMENT, domain TEXT, path TEXT, cms_type TEXT, version TEXT, theme TEXT, plugins TEXT, plugins_count INTEGER, db_name TEXT, db_user TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS databases (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, type TEXT, size_mb REAL, tables_count INTEGER, host TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS email_accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE, domain TEXT, quota_mb INTEGER, used_mb INTEGER, status TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS email_queues (id INTEGER PRIMARY KEY AUTOINCREMENT, queue_type TEXT, count INTEGER, oldest_age INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS email_stats (id INTEGER PRIMARY KEY AUTOINCREMENT, stat_type TEXT, today_count INTEGER, week_count INTEGER, spam_count INTEGER, bounce_count INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS ssl_certificates (id INTEGER PRIMARY KEY AUTOINCREMENT, domain TEXT, cert_path TEXT, issuer TEXT, expiry_date TEXT, days_left INTEGER, status TEXT, last_check TEXT, sans TEXT);
        CREATE TABLE IF NOT EXISTS rclone_remotes (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, type TEXT, total_gb REAL, used_gb REAL, files_count INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS rclone_mounts (id INTEGER PRIMARY KEY AUTOINCREMENT, mountpoint TEXT UNIQUE, remote TEXT, fstype TEXT, total_gb REAL, used_gb REAL, percent REAL, last_check TEXT);
        CREATE TABLE IF NOT EXISTS nfs_exports (id INTEGER PRIMARY KEY AUTOINCREMENT, export_path TEXT, client TEXT, options TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS nfs_mounts (id INTEGER PRIMARY KEY AUTOINCREMENT, mountpoint TEXT UNIQUE, server TEXT, export_path TEXT, total_gb REAL, used_gb REAL, percent REAL, last_check TEXT);
        CREATE TABLE IF NOT EXISTS docker_containers (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, image TEXT, status TEXT, state TEXT, ports TEXT, created TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS vpn_connections (id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT, name TEXT, interface TEXT, endpoint TEXT, status TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS tunnels (id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT, url TEXT, port INTEGER, status TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS tailscale_peers (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, dns_name TEXT, tailscale_ip TEXT, online INTEGER, last_seen TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS oom_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, killed_process TEXT, pid INTEGER, memory_used_mb INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS failed_units (id INTEGER PRIMARY KEY AUTOINCREMENT, unit TEXT UNIQUE, active_state TEXT, description TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS package_versions (id INTEGER PRIMARY KEY AUTOINCREMENT, package TEXT UNIQUE, installed_version TEXT, available_version TEXT, source TEXT, security_upgrade INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS ssh_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, ip TEXT, port INTEGER, pid INTEGER, command TEXT, login_time TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE, email TEXT, disk_quota_gb REAL, disk_used_gb REAL, status TEXT, roles TEXT, ssh_access INTEGER, home_dir TEXT, sites_count INTEGER, databases_count INTEGER, created_at TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_domains (id INTEGER PRIMARY KEY AUTOINCREMENT, domain TEXT UNIQUE, user TEXT, php_version TEXT, ssl_enabled INTEGER, config_file TEXT, document_root TEXT, status TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_php_versions (id INTEGER PRIMARY KEY AUTOINCREMENT, version TEXT UNIQUE, full_version TEXT, path TEXT, active INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS active_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, ip TEXT, login_time TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS open_ports (id INTEGER PRIMARY KEY AUTOINCREMENT, port INTEGER, protocol TEXT, process TEXT, pid INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS system_services (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, status TEXT, enabled INTEGER, active INTEGER, description TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS system_mounts (id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT, mountpoint TEXT UNIQUE, fstype TEXT, total_gb REAL, used_gb REAL, percent REAL, last_check TEXT);
        CREATE TABLE IF NOT EXISTS network_hosts (id INTEGER PRIMARY KEY AUTOINCREMENT, ip TEXT UNIQUE, mac TEXT, hostname TEXT, interface TEXT, reachable INTEGER, last_seen TEXT);
        CREATE TABLE IF NOT EXISTS firewall_rules (id INTEGER PRIMARY KEY AUTOINCREMENT, tool TEXT, chain TEXT, action TEXT, protocol TEXT, port TEXT, source TEXT, raw TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fail2ban_status (id INTEGER PRIMARY KEY AUTOINCREMENT, jail TEXT UNIQUE, currently_failed INTEGER, currently_banned INTEGER, total_banned INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fail2ban_banned_ips (id INTEGER PRIMARY KEY AUTOINCREMENT, jail TEXT, ip TEXT, banned_at TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS log_errors (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, service TEXT, level TEXT, message TEXT, count INTEGER, last_seen TEXT);
        CREATE TABLE IF NOT EXISTS disk_smart (id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT UNIQUE, model TEXT, health TEXT, temperature INTEGER, power_on_hours INTEGER, reallocated_sectors INTEGER, pending_sectors INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS redis_stats (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, used_memory_mb REAL, max_memory_mb REAL, pct_memory REAL, total_keys INTEGER, hit_rate REAL, connected_clients INTEGER, uptime_seconds INTEGER, version TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS phpfpm_pools (id INTEGER PRIMARY KEY AUTOINCREMENT, pool TEXT UNIQUE, socket TEXT, active_processes INTEGER, idle_processes INTEGER, total_processes INTEGER, slow_requests INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS nginx_access_stats (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, domain TEXT, total_reqs INTEGER, req_4xx INTEGER, req_5xx INTEGER, top_ips TEXT, top_paths TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS backup_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, remote TEXT UNIQUE, ts TEXT, status TEXT, size_gb REAL, files_count INTEGER, error TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS changelog (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, entity_type TEXT, entity_name TEXT, change_type TEXT, old_value TEXT, new_value TEXT, severity TEXT);
        CREATE TABLE IF NOT EXISTS world_model (wkey TEXT PRIMARY KEY, category TEXT, value TEXT, detail TEXT, severity TEXT DEFAULT 'info', source TEXT DEFAULT 'observed', observed_at TEXT, updated_at TEXT);
        CREATE TABLE IF NOT EXISTS health_scores (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, score INTEGER, breakdown TEXT, alerts_count INTEGER, status TEXT);
        CREATE TABLE IF NOT EXISTS dns_servers (id INTEGER PRIMARY KEY AUTOINCREMENT, server_type TEXT UNIQUE, version TEXT, config_file TEXT, zones_count INTEGER, running INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS dns_zones (id INTEGER PRIMARY KEY AUTOINCREMENT, zone_name TEXT, server_type TEXT, zone_file TEXT, serial TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS sysctl_security (id INTEGER PRIMARY KEY AUTOINCREMENT, param TEXT UNIQUE, value TEXT, recommended TEXT, status TEXT, description TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS collector_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, run_type TEXT, duration_ms INTEGER, items_count INTEGER, errors TEXT, status TEXT);
        CREATE TABLE IF NOT EXISTS cron_jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, schedule TEXT, command TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS ssh_authorized_keys (id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, key_type TEXT, key_hash TEXT, comment TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS apache_vhosts (id INTEGER PRIMARY KEY AUTOINCREMENT, domain TEXT, document_root TEXT, config_file TEXT, ssl_enabled INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS inode_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, mountpoint TEXT UNIQUE, total INTEGER, used INTEGER, free INTEGER, pct REAL, last_check TEXT);
        CREATE TABLE IF NOT EXISTS swap_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, total_gb REAL, used_gb REAL, free_gb REAL, pct REAL, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_databases (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, db_user TEXT, size_mb REAL, db_type TEXT, owner TEXT, site TEXT, charset TEXT, dump_at TEXT, created_at TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_mail_accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE, domain TEXT, login TEXT, quota_mb INTEGER, used_mb INTEGER, status TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_ftp_accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, login TEXT UNIQUE, home_dir TEXT, status TEXT, owner TEXT, site TEXT, created_at TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_backups (id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT, status TEXT, size_mb REAL, created_at TEXT, error TEXT, user TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_dns_records (id INTEGER PRIMARY KEY AUTOINCREMENT, zone TEXT, type TEXT, name TEXT, value TEXT, ttl INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_crons (id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, schedule TEXT, command TEXT, enabled INTEGER, last_run TEXT, last_status TEXT, source TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_services (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, status TEXT, version TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fastpanel_stats (id INTEGER PRIMARY KEY AUTOINCREMENT, mysql_queries_per_sec REAL, mysql_connections INTEGER, nginx_requests_total INTEGER, nginx_active_conns INTEGER, php_requests_per_min REAL, mail_queue_size INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS fp_server_stat (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, cpu REAL, la1 REAL, la5 REAL, la15 REAL,
            mem_used INTEGER, mem_total INTEGER,
            swap_used INTEGER, swap_total INTEGER
        );
        CREATE TABLE IF NOT EXISTS fp_process_stat (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, name TEXT, cpu REAL, mem INTEGER
        );
        CREATE TABLE IF NOT EXISTS fp_disk_stat (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, device TEXT,
            read_bytes INTEGER, write_bytes INTEGER,
            read_iops INTEGER, write_iops INTEGER
        );
        CREATE TABLE IF NOT EXISTS fp_net_stat (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT, interface TEXT,
            rx_bytes INTEGER, tx_bytes INTEGER,
            rx_packets INTEGER, tx_packets INTEGER
        );

        CREATE TABLE IF NOT EXISTS metrics_hourly (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT UNIQUE,
            cpu_avg REAL, cpu_max REAL,
            ram_avg REAL, ram_max REAL,
            disk_avg REAL, disk_max REAL,
            swap_avg REAL,
            la1_avg REAL, la1_max REAL
        );
        CREATE TABLE IF NOT EXISTS metrics_daily (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT UNIQUE,
            cpu_avg REAL, cpu_max REAL,
            ram_avg REAL, ram_max REAL,
            disk_avg REAL, disk_max REAL,
            swap_avg REAL,
            la1_avg REAL, la1_max REAL
        );
        CREATE TABLE IF NOT EXISTS cassandra_config (id INTEGER PRIMARY KEY AUTOINCREMENT, cle TEXT UNIQUE, etat TEXT, valeur TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS storage_health (id INTEGER PRIMARY KEY AUTOINCREMENT, nom TEXT UNIQUE, type TEXT, etat TEXT, detail TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS interfaces (id INTEGER PRIMARY KEY AUTOINCREMENT, nom TEXT UNIQUE, etat TEXT, adresses TEXT, route_defaut INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS hardware_state (id INTEGER PRIMARY KEY AUTOINCREMENT, temp_max REAL, batterie TEXT, heure_synchro TEXT, fuseau TEXT, os TEXT, arch TEXT, virtualisation TEXT, pare_feu TEXT, securite_noyau TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS sensor_health (famille TEXT PRIMARY KEY, periode_s INTEGER, dernier_ok TEXT, derniere_erreur TEXT, erreur TEXT, n_lignes INTEGER, n_precedent INTEGER, duree_ms INTEGER);
        CREATE TABLE IF NOT EXISTS mounts_history (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, mountpoint TEXT, used_gb REAL, total_gb REAL);
        CREATE INDEX IF NOT EXISTS idx_mounts_history ON mounts_history(mountpoint, ts);
        CREATE TABLE IF NOT EXISTS proc_mem_history (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, nom TEXT, rss_mb REAL);
        CREATE INDEX IF NOT EXISTS idx_proc_mem_history ON proc_mem_history(nom, ts);
        CREATE TABLE IF NOT EXISTS projections (cle TEXT PRIMARY KEY, valeur TEXT, severite TEXT, detail TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS backups_state (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT UNIQUE, type TEXT, dernier TEXT, age_h REAL, taille_mb REAL, taille_prec_mb REAL, hors_machine INTEGER, etat TEXT, detail TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS config_contenu (path TEXT PRIMARY KEY, texte TEXT);
        CREATE TABLE IF NOT EXISTS correlations (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, entite TEXT, alerte TEXT, causes TEXT);
        CREATE TABLE IF NOT EXISTS paquets_curseur (source TEXT PRIMARY KEY, inode INTEGER, position INTEGER);
        CREATE TABLE IF NOT EXISTS controles (id INTEGER PRIMARY KEY AUTOINCREMENT, nom TEXT UNIQUE, ok INTEGER, valeur TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS mesures_diverses (id INTEGER PRIMARY KEY AUTOINCREMENT, cle TEXT UNIQUE, categorie TEXT, valeur TEXT, severite TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS exposition (id INTEGER PRIMARY KEY AUTOINCREMENT, port INTEGER UNIQUE, processus TEXT, portee TEXT, public INTEGER, valeur TEXT, sensible INTEGER, ip_publique TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS reverse_proxies (id INTEGER PRIMARY KEY AUTOINCREMENT, nom TEXT, chemin TEXT, vers TEXT, port INTEGER, genre TEXT, tls INTEGER, last_check TEXT);
        CREATE TABLE IF NOT EXISTS ssh_logins (id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, ip TEXT, methode TEXT, cle TEXT, nombre INTEGER, premiere TEXT, derniere TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS logiciels (id INTEGER PRIMARY KEY AUTOINCREMENT, nom TEXT UNIQUE, installe INTEGER, chemin TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS apt_updates (id INTEGER PRIMARY KEY AUTOINCREMENT, total INTEGER, securite INTEGER, paquets TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS system_state (id INTEGER PRIMARY KEY AUTOINCREMENT, uptime_s INTEGER, reboot_required INTEGER, reboot_pkgs TEXT, tailscale TEXT, tailscale_ip TEXT, last_check TEXT);
        CREATE TABLE IF NOT EXISTS config_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT UNIQUE,
            sha256 TEXT,
            size INTEGER,
            mtime REAL,
            last_check TEXT
        );
    """)
    conn.commit()
    conn.close()
    print("[COLLECTOR] Tables initialisées (V18 : rétention, dérive de configuration)")

# ============================================================
# FONCTIONS UTILITAIRES
# ============================================================
def run_cmd_ex(cmd, timeout=10, input_data=None, utf8=False):
    """Lance une commande et rend (code_retour, sortie, erreurs). Le code est None quand la commande n'a pas pu tourner
    (introuvable, délai dépassé) : `erreurs` en dit alors la raison. Une sortie vide AVEC un code 0 est une vraie absence
    de résultat ; sans ce code, un échec se lisait « rien à signaler » (11-2026 : audit du Sensorium)."""
    try:
        # utf8 : un de nos outils Python, dont la sortie accentuée doit se lire pareil partout (sous Windows le parent lit en cp1252, l'enfant peut écrire en UTF-8)
        plus = {"encoding": "utf-8", "env": dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")} if utf8 else {}
        if isinstance(cmd, list):
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, input=input_data, **plus)
        else:
            r = subprocess.run(cmd, shell=True, capture_output=True, text=True, errors="replace", timeout=timeout, input=input_data, **plus)
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return None, "", "délai de %ss dépassé" % timeout
    except Exception as e:
        return None, "", str(e)[:200]


def run_cmd(cmd, timeout=10, input_data=None):
    """La sortie (standard + erreurs) d'une commande, ou "" quand elle n'a pas pu tourner. Pour distinguer « rien » d'« échec » :
    run_cmd_strict ; pour du JSON : run_json (la sortie d'erreurs ne se mêle pas au document)."""
    rc, out, err = run_cmd_ex(cmd, timeout, input_data)
    if rc is None:
        return ""
    return (out + err).strip()


def run_cmd_strict(cmd, timeout=10, input_data=None):
    """La sortie standard d'une commande qui a RÉUSSI ; lève RuntimeError sinon (non lancée, délai, code ≠ 0). À employer là
    où une réponse vide signifie « rien à signaler » : un échec ne doit pas s'y confondre."""
    rc, out, err = run_cmd_ex(cmd, timeout, input_data)
    if rc is None or rc != 0:
        raise RuntimeError("commande en échec (%s) : %s" % (("code %s" % rc) if rc is not None else "non lancée",
                                                            (err or out).strip()[:160] or "sans message"))
    return out.strip()


def run_json(cmd, defaut, timeout=10):
    """Le document JSON qu'une commande écrit sur sa sortie standard ; `defaut` si elle est vide ou illisible. La sortie d'erreurs
    (un avertissement de tailscale, de smartctl) ne se mêle plus au JSON."""
    _rc, out, _err = run_cmd_ex(cmd, timeout)
    try:
        return json.loads(out) if out.strip() else defaut
    except ValueError:
        return defaut


# LE BATTEMENT (sd_notify). Sous WatchdogSec, systemd relance un collecteur qui ne donne plus signe de vie : un blocage
# (fils pendus, base verrouillée) n'est pas un plantage, `Restart=on-failure` ne le voyait pas. Sans NOTIFY_SOCKET, rien.
_BATTEMENT = {"t": 0.0}
_DEMARRE = time.time()
VERSION_DEMON = "6.1-opt"
_PASSES = {"rapide": {"fin": 0.0, "duree": 0.0, "n": 0, "en_cours": False}, "complete": {"fin": 0.0, "duree": 0.0, "n": 0, "en_cours": False}}


def _noter_passe(nom: str, t0: float):
    """Une passe de relevés vient de finir : quand, et en combien de temps (ce que l'écran du démon montre)."""
    p = _PASSES[nom]
    p["fin"], p["duree"], p["n"], p["en_cours"] = time.time(), round(time.monotonic() - t0, 2), p["n"] + 1, False


def etat_du_demon() -> dict:
    """L'état du démon, dit par lui-même : processus, âge, mémoire, base, battement du watchdog, durée de ses passes."""
    rss = 0
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for l in f:
                if l.startswith("VmRSS:"):
                    rss = int(l.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    base = 0
    for suffixe in ("", "-wal"):
        try:
            base += os.path.getsize(DB_PATH + suffixe)
        except OSError:
            pass
    maintenant = time.time()
    return {"version": VERSION_DEMON, "pid": os.getpid(), "demarre": datetime.fromtimestamp(_DEMARRE, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "duree_s": int(maintenant - _DEMARRE), "rss_mo": rss, "base_octets": base, "watchdog_s": int(os.environ.get("WATCHDOG_USEC", "0") or 0) // 1000000,
            "battement_il_y_a_s": int(maintenant - _BATTEMENT["t"]) if _BATTEMENT["t"] else None,
            "passes": {k: dict(v, il_y_a_s=int(maintenant - v["fin"]) if v["fin"] else None) for k, v in _PASSES.items()},
            "retention_jours": RETENTION_CHANGELOG_DAYS}


def _notifier(etat: str):
    adresse = os.environ.get("NOTIFY_SOCKET")
    if not adresse:
        return
    try:
        if adresse.startswith("@"):
            adresse = "\0" + adresse[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(etat.encode(), adresse)
    except Exception:
        pass


def _battement():
    """Signale à systemd que la boucle vit (au plus un message toutes les 10 s)."""
    if time.time() - _BATTEMENT["t"] >= 10:
        _BATTEMENT["t"] = time.time()
        _notifier("WATCHDOG=1")


# PERF[O2]: Lecture unique de /proc/meminfo partagée par get_ram() et get_swap().
# Avant : 2 open("/proc/meminfo") séparés par cycle de métriques.
# Après : 1 open → dict réutilisé par les deux fonctions.
def _read_meminfo() -> dict:
    """Lit /proc/meminfo une seule fois et retourne un dict {clé: int_kB}."""
    mi: dict = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    mi[k.strip()] = int(v.strip().split()[0])
    except Exception:
        pass
    return mi

_CPU_ECH = {"v": None, "t": 0.0, "fil": None}
_CPU_VERROU = threading.Lock()


def _cpu_stat():
    """(inactif, total) de la ligne « cpu » de /proc/stat, ou None."""
    try:
        with open("/proc/stat") as f:
            vals = list(map(int, f.readline().split()[1:]))
        return vals[3], sum(vals)
    except Exception:
        return None


def _cpu_echantillonneur():
    """Mesure le processeur toutes les 2 s, en arrière-plan : GET_METRICS lit la dernière valeur au lieu de dormir 0,3 s."""
    prec = _cpu_stat()
    while True:
        time.sleep(2.0)
        cur = _cpu_stat()
        if prec and cur:
            _CPU_ECH["v"] = round(100.0 * (1 - (cur[0] - prec[0]) / max(cur[1] - prec[1], 1)), 1)
            _CPU_ECH["t"] = time.time()
        prec = cur


def get_cpu():
    """Le processeur (%) moyenné sur les 2 dernières secondes. Le premier appel, ou un échantillonneur en retard, retombe sur la
    mesure bloquante d'avant (0,3 s)."""
    with _CPU_VERROU:
        if _CPU_ECH["fil"] is None:
            _CPU_ECH["fil"] = threading.Thread(target=_cpu_echantillonneur, daemon=True, name="cpu-echantillon")
            _CPU_ECH["fil"].start()
    if _CPU_ECH["v"] is not None and time.time() - _CPU_ECH["t"] < 15:
        return _CPU_ECH["v"]
    a = _cpu_stat()
    if not a:
        return 0.0
    time.sleep(0.3)
    b = _cpu_stat()
    if not b:
        return 0.0
    return round(100.0 * (1 - (b[0] - a[0]) / max(b[1] - a[1], 1)), 1)


def get_ram(mi: dict = None):
    # PERF[O2]: accepte un dict pré-lu pour éviter une seconde lecture fichier.
    if mi is None:
        mi = _read_meminfo()
    try:
        total = mi.get("MemTotal", 1)
        avail = mi.get("MemAvailable", total)
        used  = total - avail
        return {
            "percent":  round(100.0 * used / total, 1),
            "total_gb": round(total / 1024**2, 1),
            "used_gb":  round(used  / 1024**2, 1),
        }
    except Exception:
        return {"percent": 0, "total_gb": 0, "used_gb": 0}

def get_swap(mi: dict = None):
    # PERF[O2]: accepte un dict pré-lu pour éviter une seconde lecture fichier.
    if mi is None:
        mi = _read_meminfo()
    try:
        total = mi.get("SwapTotal", 0)
        free  = mi.get("SwapFree",  0)
        used  = total - free
        pct   = round(100.0 * used / total, 1) if total > 0 else 0.0
        return {
            "percent":  pct,
            "total_gb": round(total / 1024**2, 1),
            "used_gb":  round(used  / 1024**2, 1),
            "free_gb":  round(free  / 1024**2, 1),
        }
    except Exception:
        return {"percent": 0.0, "total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0}

def get_disk():
    try:
        stat = os.statvfs("/")
        total = stat.f_blocks * stat.f_frsize
        free  = stat.f_bfree  * stat.f_frsize
        used  = total - free
        # Le pourcentage de `df` : utilisé / (utilisé + disponible POUR LES UTILISATEURS). Avec la réserve
        # root comptée comme libre, le disque paraissait moins plein que ce que df affiche (08-10).
        dispo = stat.f_bavail * stat.f_frsize
        return {"percent": round(100.0 * used / max(used + dispo, 1), 1),
                "total_gb": round(total / 1024**3, 1),
                "used_gb":  round(used  / 1024**3, 1)}
    except Exception:
        return {"percent": 0, "total_gb": 0, "used_gb": 0}

def get_load():
    try:
        with open("/proc/loadavg") as f:
            parts = f.read().split()
        return float(parts[0]), float(parts[1]), float(parts[2])
    except Exception:
        return 0.0, 0.0, 0.0

def get_top_processes():
    procs = []
    out = run_cmd("ps aux --sort=-%cpu --no-headers | head -14")
    for line in out.splitlines():
        parts = line.split(None, 10)
        if len(parts) >= 11 and "ps aux --sort=-%cpu" not in parts[10]:          # la sonde ne se compte pas elle-même (ni le shell qui la porte)
            try:
                procs.append({"user": parts[0], "cpu": float(parts[2]), "command": parts[10][:50]})
            except Exception:
                pass
    return procs[:10]

_CONTENEURS_PAR_ID = {}          # identifiant de conteneur → nom, tenu par collect_docker_containers : il dit à quel conteneur appartient un processus


def _cgroup_de(pid) -> str:
    try:
        return Path("/proc/%d/cgroup" % pid).read_text()
    except Exception:
        return ""


def get_processes_detail():
    """Les plus gourmands en processeur et en mémoire, avec leur numéro, leur mémoire, leur âge et ce qui les porte (service, conteneur, session)."""
    return _releves.processus(run_cmd(_releves.SONDE_PS, timeout=5) or "", _cgroup_de, dict(_CONTENEURS_PAR_ID))


# PERF[O2]: collect_metrics() lit /proc/meminfo une seule fois pour RAM + SWAP.
def collect_metrics():
    mi   = _read_meminfo()          # une seule lecture fichier
    cpu  = get_cpu()
    ram  = get_ram(mi)              # passe le dict déjà lu
    disk = get_disk()
    swap = get_swap(mi)             # passe le même dict
    l1, l5, l15 = get_load()
    return {
        "ts":           datetime.now().isoformat(),
        "cpu_pct":      cpu,
        "ram_pct":      ram["percent"],
        "disk_pct":     disk["percent"],
        "swap_pct":     swap["percent"],
        "ram_total_gb": ram["total_gb"],  "ram_used_gb":  ram["used_gb"],
        "disk_total_gb":disk["total_gb"], "disk_used_gb": disk["used_gb"],
        "disk_free_gb": disk["total_gb"] - disk["used_gb"],
        "swap_total_gb":swap["total_gb"], "swap_used_gb": swap["used_gb"],
        "load_1m": l1, "load_5m": l5, "load_15m": l15,
        "top_processes": get_top_processes(), "services": {}, "alerts": []
    }

# ============================================================
# FASTPANEL 2 — CONFIGURATION ET HELPERS (v6.1 CORRIGÉ)
# ============================================================
# Architecture réelle de FastPanel 2 :
#   - CLI officiel : /usr/local/bin/mogwai (source primaire — toujours fiable)
#   - API REST     : http://127.0.0.1:<port>/api/... (Bearer JWT)
#   - Auth         : POST /login {username, password} → {token: "JWT"}
#   - Stockage    : SQLite en mode WAL — /usr/local/fastpanel2/app/db/fastpanel2.db
#     (FP2 n'utilise PAS MySQL pour ses propres données ; les champs database_*
#      de parameters.yml sont vides sur une installation standard. Le MySQL du
#      serveur n'héberge que les bases DES SITES, pas la config du panel.)
#   - Schéma réel constaté (2026-08-05) : les tables `domain`, `site`,
#     `ftp_account`, `certificate`, `panel_account`, `db` existent bien. Il n'y a
#     en revanche NI table `user` NI table `ssl_certificate` — noms qu'employait
#     à tort l'accès direct côté agent.
#   - Les stats (CPU/RAM/disk) sont lues depuis /proc par FP2 — pas de table dédiée

FP_PARAM_FILES = [
    "/usr/local/fastpanel2/app/config/parameters.yml",
    "/usr/local/fastpanel2/app/config/parameters.yaml",
    "/usr/local/fastpanel2/config/database.yml",
    "/etc/fastpanel2/config.yml",
]
FP_USER_HOME  = "/var/www/fastuser/data/www"
FP_MOGWAI_BIN = "/usr/local/bin/mogwai"

# [FP3]: Cache JWT — le token dure plusieurs heures, on évite le re-login
_fp_jwt_token:    str   = ""
_fp_panel_port:   int   = 8888
_fp_panel_creds:  dict  = {}          # {"username": ..., "password": ...}
_fp_load_lock     = threading.Lock()  # double-checked locking


# ── Détection du port panel FP2 ──────────────────────────────────────────────
def _fp_detect_port() -> int:
    """[FP8] Détecte le port d'écoute du panel FP2 depuis sa config nginx."""
    global _fp_panel_port
    # 1. Chercher dans la config nginx de FP2
    for ndir in ["/etc/nginx/fastpanel2", "/etc/nginx/conf.d"]:
        nd = Path(ndir)
        if not nd.exists():
            continue
        for conf in nd.rglob("*.conf"):
            try:
                content = conf.read_text(errors="replace")
                m = re.search(r"proxy_pass\s+http://127\.0\.0\.1:(\d+)", content)
                if m:
                    _fp_panel_port = int(m.group(1))
                    return _fp_panel_port
            except Exception:
                pass
    # 2. Chercher dans les fichiers de config FP2 directs
    for pf in FP_PARAM_FILES:
        if Path(pf).exists():
            try:
                content = Path(pf).read_text(errors="replace")
                m = re.search(r"(?:port|listen)[:\s]+(\d{4,5})", content)
                if m and 1024 < int(m.group(1)) < 65535:
                    _fp_panel_port = int(m.group(1))
                    return _fp_panel_port
            except Exception:
                pass
    return 8888


def _fp_panel_base() -> str:
    return f"http://127.0.0.1:{_fp_panel_port}"


# ── Lecture des credentials admin depuis les configs FP2 ─────────────────────
def _fp_load_admin_creds() -> dict:
    """Lit les credentials admin depuis les fichiers de config FP2."""
    global _fp_panel_creds
    if _fp_panel_creds:
        return _fp_panel_creds
    with _fp_load_lock:
        if _fp_panel_creds:
            return _fp_panel_creds
        for pf in FP_PARAM_FILES:
            if not Path(pf).exists():
                continue
            try:
                content = Path(pf).read_text(errors="replace")
                params = {}
                for line in content.splitlines():
                    line = line.strip()
                    if ": " in line and not line.startswith("#"):
                        k, _, v = line.partition(": ")
                        params[k.strip()] = v.strip().strip("'\" ")
                # Chercher username/password admin dans les paramètres
                user = params.get("admin_username",
                       params.get("fp_admin_username",
                       params.get("username", "fastuser")))
                pwd  = params.get("admin_password",
                       params.get("fp_admin_password",
                       params.get("secret", "")))
                if pwd:
                    _fp_panel_creds = {"username": user, "password": pwd}
                    return _fp_panel_creds
            except Exception:
                pass
        # Fallback : fichier de credentials dédié
        cred_files = [
            os.environ.get("SENSORIUM_FASTPANEL_CREDS") or "/etc/cassandra/fastpanel_creds.txt",
            "/root/.fastpanel_creds",
        ]
        for cf in cred_files:
            if Path(cf).exists():
                try:
                    lines = Path(cf).read_text().strip().splitlines()
                    if len(lines) >= 2:
                        _fp_panel_creds = {"username": lines[0].strip(),
                                           "password": lines[1].strip()}
                        return _fp_panel_creds
                except Exception:
                    pass
    return {}


# ── Authentification JWT ──────────────────────────────────────────────────────
def _fp_api_login() -> str:
    """[FP3] Obtient un Bearer JWT via POST /login. Cache le token ; _fp_api_get le jette quand FastPanel le refuse."""
    global _fp_jwt_token, _fp_panel_creds
    if _fp_jwt_token:
        return _fp_jwt_token
    creds = _fp_load_admin_creds()
    if not creds:
        return ""
    import urllib.request
    import urllib.error
    try:
        payload = json.dumps({"username": creds["username"],
                              "password": creds["password"]}).encode()
        req = urllib.request.Request(
            f"{_fp_panel_base()}/login",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            _fp_jwt_token = data.get("token", "")
            return _fp_jwt_token
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            _fp_panel_creds = {}        # mot de passe changé : les fichiers seront relus au prochain essai
        print(f"[FP] Login échoué : HTTP {e.code}", file=sys.stderr)
        return ""
    except Exception as e:
        print(f"[FP] Login échoué: {e}", file=sys.stderr)
        return ""


def _fp_api_get(endpoint: str) -> dict:
    """[FP2] Appel API REST FP2 avec Bearer JWT — endpoints corrects /api/... Un jeton refusé (401/403) est jeté et l'appel refait
    UNE fois avec un jeton neuf : sans cela, après l'expiration du premier, toute la famille FastPanel rendait {} sans un mot."""
    global _fp_jwt_token
    import urllib.request
    import urllib.error
    for essai in (1, 2):
        token = _fp_jwt_token or _fp_api_login()
        if not token:
            return {}
        try:
            req = urllib.request.Request(
                _fp_panel_base() + endpoint,
                headers={"Authorization": f"Bearer {token}",
                         "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and essai == 1:
                _fp_jwt_token = ""
                continue
            return {}
        except Exception:
            return {}
    return {}


def _fp_api_get_list(endpoint: str) -> list:
    """Appel API et retourne toujours une liste (data[] ou [] si absent)."""
    data = _fp_api_get(endpoint)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("data", "items", "results", "list"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


# ── mogwai CLI wrapper ────────────────────────────────────────────────────────
def _mogwai(args: list, timeout: int = 15) -> str:
    """[FP1] Appelle le CLI mogwai officiel de FastPanel 2."""
    if not Path(FP_MOGWAI_BIN).exists():
        return ""
    try:
        r = subprocess.run(
            [FP_MOGWAI_BIN] + args,
            capture_output=True, text=True, errors="replace", timeout=timeout
        )
        return r.stdout.strip()
    except Exception:
        return ""


def _mogwai_parse_table(output: str) -> list[dict]:
    """Parse la sortie tabulaire de mogwai (colonnes séparées par des espaces multiples). Le calcul est un POINT D'ÉVOLUTION : points/EC_mogwai_table.py."""
    return _point("mogwai_table", {"output": output})["valeur"]


# PERF[O1] — lru_cache sur _fp_available() : 8+ appels → 1 syscall réel
@lru_cache(maxsize=1)
def _fp_available() -> bool:
    """FastPanel 2 détecté si mogwai CLI OU config OU dossier installation."""
    # Détection fiable : le binaire mogwai est la signature officielle de FP2
    if Path(FP_MOGWAI_BIN).exists():
        return True
    if any(Path(f).exists() for f in FP_PARAM_FILES):
        return True
    return any(Path(p).exists() for p in [
        "/etc/nginx/fastpanel2",
        "/usr/local/fastpanel2",
        "/var/www/fastuser",
    ])


# ============================================================
# FASTPANEL 2 — COLLECTEURS CORRIGÉS (v6.1)
# ============================================================

def collect_fastpanel_users() -> list:
    """[FP1→FP2→FS] Users FP2 : mogwai → API /api/users → scan /var/www. La forme de chaque source est un POINT D'ÉVOLUTION (points/EC_fp_formes.py)."""
    now = datetime.now().isoformat()
    if not _fp_available():
        return []

    # [FP0] La base de FastPanel d'abord : elle seule donne les rôles, l'accès
    # SSH et le quota réel. Le balayage de /var/www ne devinait qu'un login.
    users = _fp_formes({"op": "users_base", "liste": _fp_sqlite_users(), "now": now})
    if users:
        return users

    # [FP2] API REST — endpoint correct : GET /api/users
    users = _fp_formes({"op": "users_api", "api_users": _fp_api_get_list("/api/users"), "now": now})
    if users:
        return users

    # [FS] Fallback filesystem : scan /var/www/<user>/data/
    base = Path(FP_USER_HOME).parent.parent  # → /var/www/
    dossiers = []
    if base.exists():
        for d in base.iterdir():
            if not d.is_dir() or d.name.startswith("."):
                continue
            data_dir = d / "data"
            if not data_dir.exists():
                continue
            try:
                out = run_cmd(f"du -sb {shlex.quote(str(data_dir))} 2>/dev/null")
            except Exception:
                out = ""
            dossiers.append([d.name, out])
    return _fp_formes({"op": "users_dossiers", "dossiers": dossiers, "now": now})


_NOM_SITE_VALIDE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})$")


def _nom_de_site_valide(nom) -> bool:
    """Un nom d'hôte, rien d'autre : ni le « _ » de la page par défaut de nginx, ni une ligne de tirets, ni un
    joker. Deux « sites fantômes » recevaient des alertes de sauvegarde (24-09)."""
    return bool(_NOM_SITE_VALIDE.match(str(nom or "").strip().rstrip(".").lower()))


def collect_fastpanel_domains() -> list:
    """Les sites de FastPanel, sans ce qui n'est pas un nom d'hôte (quel que soit le chemin qui l'a amené)."""
    return [d for d in (_collect_fastpanel_domains_brut() or []) if not isinstance(d, dict) or _nom_de_site_valide(d.get("domain"))]


def _fp_certs(noms) -> dict:
    """Pour chaque nom de site : la sortie d'openssl sur son certificat Let's Encrypt (la date d'expiration), ou None si le certificat n'existe pas. Les LECTURES restent ici."""
    certs = {}
    for n in noms:
        if not n or "/" in n or ".." in n or n.startswith("."):
            certs[n] = None            # le nom vient d'une source tierce (FastPanel, nginx) : jamais de chemin construit avec
            continue
        cert_path = f"/etc/letsencrypt/live/{n}/cert.pem"
        if Path(cert_path).exists():
            certs[n] = run_cmd(f"openssl x509 -in {shlex.quote(cert_path)} -noout -enddate 2>/dev/null")
        else:
            certs[n] = None
    return certs


def _collect_fastpanel_domains_brut() -> list:
    """[FP1→FP2→FS] Sites/domaines FP2 : mogwai → API /api/sites/list → nginx scan. La forme de chaque source est un POINT D'ÉVOLUTION (points/EC_fp_formes.py)."""
    now = datetime.now().isoformat()
    if not _fp_available():
        return []

    # [FP1] mogwai sites list — sortie tabulaire officielle
    rows = _mogwai_parse_table(_mogwai(["sites", "list"]))
    noms = [r.get("server_name", "") for r in rows if r.get("server_name", "")]
    domains = _fp_formes({"op": "domains_mogwai", "rows": rows, "certs": _fp_certs(noms), "now": now})
    if domains:
        return domains

    # [FP2] API REST — endpoint correct : GET /api/sites/list
    api_sites = _fp_api_get_list(
        "/api/sites/list?filter[limit]=1000&filter[type]=all&filter[offset]=0"
    )
    noms = [x.get("server_name", x.get("name", "")) for x in api_sites if x.get("server_name", x.get("name", ""))]
    domains = _fp_formes({"op": "domains_api", "api_sites": api_sites, "certs": _fp_certs(noms), "now": now})
    if domains:
        return domains

    # [FS] Fallback : scan configs nginx FastPanel 2
    nginx_dirs = [
        "/etc/nginx/sites-enabled", "/etc/nginx/conf.d",
        "/etc/nginx/fastpanel2", "/etc/nginx/vhosts.d",
    ]
    contenus = []
    for ndir in nginx_dirs:
        nd = Path(ndir)
        if not nd.exists():
            continue
        for conf in nd.rglob("*.conf"):
            try:
                contenus.append(conf.read_text(errors="replace"))
            except Exception:
                pass
    noms = _fp_formes({"op": "domains_nginx_noms", "contenus": contenus, "now": now})
    return _fp_formes({"op": "domains_nginx", "contenus": contenus, "certs": _fp_certs(noms), "now": now})


_FP_SQLITE_PATHS = ("/usr/local/fastpanel2/app/db/fastpanel2.db",
                    "/usr/local/fastpanel/app/db/fastpanel.db")


def _fp_sqlite_query(sql: str) -> list:
    """Interroge la base de FastPanel en LECTURE SEULE STRICTE.

    C'est la base d'un autre programme, en service : `mode=ro` empêche SQLite
    d'écrire quoi que ce soit, jusqu'au journal qui suffirait à la verrouiller."""
    import sqlite3 as _sq
    for p in _FP_SQLITE_PATHS:
        if not os.path.isfile(p) or not os.access(p, os.R_OK):
            continue
        try:
            conn = _sq.connect("file:%s?mode=ro" % p, uri=True, timeout=5)
            try:
                return conn.execute(sql).fetchall()
            finally:
                conn.close()
        except Exception as e:
            print(f"[FP-SQLITE] {str(e)[:150]}", file=sys.stderr)
    return []


def _fp_sqlite_users() -> list:
    """Comptes du panneau : rôles, accès SSH, quota, sites et bases possédés."""
    rows = _fp_sqlite_query(
        "SELECT p.username, COALESCE(p.restore_email,''), COALESCE(p.status,'active'), "
        "       COALESCE(p.roles,''), COALESCE(p.ssh_access,0), COALESCE(p.quota_value,0), "
        "       COALESCE(p.home_dir,''), COALESCE(p.created_at,''), "
        "       (SELECT COUNT(*) FROM site s WHERE s.owner_id = p.id), "
        "       (SELECT COUNT(*) FROM db d WHERE d.owner_id = p.id) "
        "FROM panel_account p ORDER BY p.username")
    out = []
    for r in rows:
        if not r or not r[0]:
            continue
        # `quota_value` est en octets.
        q = round(float(r[5] or 0) / 1073741824.0, 2)
        out.append({"username": r[0], "email": r[1], "status": r[2],
                    "roles": r[3], "ssh_access": 1 if str(r[4]) in ("1", "True", "true") else 0,
                    "disk_quota_gb": q, "home_dir": r[6],
                    "created_at": str(r[7] or "")[:19],
                    "sites_count": r[8], "databases_count": r[9]})
    return out


def _fp_sqlite_ftp() -> list:
    """Comptes FTP avec le site qu'ils servent."""
    rows = _fp_sqlite_query(
        "SELECT f.name, COALESCE(f.home_dir,''), "
        "       CASE WHEN CAST(f.enabled AS TEXT) IN ('1','true') THEN 'active' "
        "            ELSE 'suspended' END, "
        "       COALESCE(p.username,''), COALESCE(s.domain,''), COALESCE(f.created,'') "
        "FROM ftp_account f "
        "LEFT JOIN panel_account p ON f.owner_id = p.id "
        "LEFT JOIN site s ON f.virtualhost_id = s.id ORDER BY f.name")
    return [{"login": r[0], "home_dir": r[1], "status": r[2], "owner": r[3],
             "site": r[4], "created_at": str(r[5] or "")[:19]}
            for r in rows if r and r[0]]


def _fp_sqlite_databases() -> list:
    rows = _fp_sqlite_query(
        "SELECT d.name, COALESCE(d.engine,'mysql'), COALESCE(d.size,0), "
        "       COALESCE(p.username,''), COALESCE(s.domain,''), COALESCE(d.charset,''), "
        "       COALESCE(d.dump_at,''), COALESCE(d.created_at,''), "
        "       (SELECT GROUP_CONCAT(du.login, ', ') FROM datbases_users lu "
        "        JOIN database_user du ON du.id = lu.user_id "
        "        WHERE lu.database_id = d.id) "
        "FROM db d "
        "LEFT JOIN panel_account p ON d.owner_id = p.id "
        "LEFT JOIN site s ON d.site_id = s.id "
        "ORDER BY d.name")
    out = []
    for r in rows:
        if not r or not r[0]:
            continue
        out.append({
            "name": r[0], "db_user": r[8] or "", "db_type": r[1] or "mysql",
            # `db.size` est en octets côté FastPanel.
            "size_mb": round(float(r[2] or 0) / 1048576.0, 2),
            "owner": r[3] or "", "site": r[4] or "", "charset": r[5] or "",
            "dump_at": str(r[6] or "")[:19], "created_at": str(r[7] or "")[:19],
        })
    return out


def collect_fastpanel_databases() -> list:
    """[FP2→MySQL] Bases de données : API /api/db → mysql information_schema. La forme de chaque source est un POINT D'ÉVOLUTION (points/EC_fp_formes.py)."""
    now = datetime.now().isoformat()
    if not _fp_available():
        return []

    # [FP2→SQLite] La base de FastPanel EN PREMIER : elle seule connaît le
    # propriétaire, les utilisateurs MySQL (via `datbases_users`, la faute de
    # frappe est de FastPanel) et `db.site_id` — le rattachement au site.
    # L'API et `information_schema` ne donnent que le nom et la taille, d'où
    # les colonnes « User DB » et « Propriétaire » restées vides à l'écran.
    dbs = _fp_formes({"op": "dbs_base", "liste": _fp_sqlite_databases(), "now": now})
    if dbs:
        return dbs

    # [FP2] API — FP2 gère des bases utilisateurs, pas sa propre DB
    # Note: endpoint non documenté officiellement, on tente /api/db/list
    dbs = _fp_formes({"op": "dbs_api", "api_dbs": _fp_api_get_list("/api/db/list?filter[limit]=1000"), "now": now})
    if dbs:
        return dbs

    # [MySQL] Fallback : information_schema (toujours disponible si MySQL est installé)
    out = run_cmd(
        "mysql -u root --batch --silent --skip-column-names -e "
        "\"SELECT table_schema, ROUND(SUM(data_length+index_length)/1024/1024,2) "
        "FROM information_schema.tables GROUP BY table_schema\" 2>/dev/null"
    )
    return _fp_formes({"op": "dbs_mysql", "texte": out, "now": now})


def _fp_formes(entree) -> list:
    """Ce que le collecteur a lu de FastPanel, mis en forme. La forme est un POINT D'ÉVOLUTION : points/EC_fp_formes.py ; les LECTURES (mogwai, API, fichiers) restent ici."""
    return _point("fp_formes", entree)["valeur"]


def _sys_formes(op, **entree):
    """Ce que le collecteur a lu du système, mis en forme. La forme est un POINT D'ÉVOLUTION : points/EC_sys_formes.py ; les LECTURES (commandes, fichiers) et les replis restent ici."""
    entree["op"] = op
    return _point("sys_formes", entree)["valeur"]


def collect_fastpanel_mail() -> list:
    """[FP1→FP2→FS] Comptes mail : mogwai → API /api/email → postfix fallback."""
    now = datetime.now().isoformat()
    if not _fp_available():
        return []

    # [FP1] mogwai emails boxes list — liste toutes les boîtes
    comptes = _fp_formes({"op": "mail_mogwai", "rows": _mogwai_parse_table(_mogwai(["emails", "boxes", "list"])), "now": now})
    if comptes:
        return comptes

    # [FP2] API — endpoint non officiel, tentative
    comptes = _fp_formes({"op": "mail_api", "boxes": _fp_api_get_list("/api/email/boxes?filter[limit]=1000"), "now": now})
    if comptes:
        return comptes

    # [FS] Fallback postfix virtual/vmailbox
    fichiers = []
    for vfile in ["/etc/postfix/virtual", "/etc/postfix/vmailbox"]:
        if not Path(vfile).exists():
            continue
        try:
            fichiers.append([vfile, Path(vfile).read_text(errors="replace")])
        except Exception:
            pass
    return _fp_formes({"op": "mail_postfix", "fichiers": fichiers, "now": now})


def collect_fastpanel_ftp() -> list:
    """[FP6] Comptes FTP : base FastPanel → scan proftpd/vsftpd/pure-ftpd.

    Le commentaire d'origine affirmait que « FP2 n'expose pas de table FTP » :
    c'est faux, `ftp_account` existe et porte même `virtualhost_id`, donc le
    site servi. Le balayage des fichiers de mots de passe ne le savait pas."""
    now = datetime.now().isoformat()
    if not _fp_available():
        return []

    comptes = _fp_formes({"op": "ftp_base", "liste": _fp_sqlite_ftp(), "now": now})
    if comptes:
        return comptes

    def texte(chemin):
        """Le contenu d'un fichier de serveur FTP, ou None s'il n'existe pas ou ne se lit pas."""
        f = Path(chemin)
        if not f.exists():
            return None
        try:
            return f.read_text(errors="replace")
        except Exception:
            return None

    # [FP6-A] proftpd, [FP6-B] pure-ftpd, [FP6-C] vsftpd
    comptes = _fp_formes({"op": "ftp_fichiers", "proftpd": texte("/etc/proftpd/passwd"), "pure": texte("/etc/pure-ftpd/pureftpd.passwd"), "vsftpd": texte("/etc/vsftpd.userlist"), "now": now})
    if comptes:
        return comptes

    # [FP6-D] FTP via FP2 stockés dans les homes utilisateurs : FP2 crée des comptes FTP comme sous-utilisateurs Linux
    utilisateurs = []
    for user in _fp_get_fp2_usernames():
        ftp_dir = Path(f"/var/www/{user}/data/ftp")
        if ftp_dir.exists():
            utilisateurs.append([user, [[sub.name, str(sub)] for sub in ftp_dir.iterdir() if sub.is_dir()]])
    return _fp_formes({"op": "ftp_dossiers", "utilisateurs": utilisateurs, "now": now})


def _fp_get_fp2_usernames() -> list:
    """Retourne la liste des noms d'utilisateurs FP2 (depuis /var/www/ ou API)."""
    users = []
    # Depuis l'API si disponible
    api_users = _fp_api_get_list("/api/users")
    if api_users:
        return [u.get("username", u.get("login", "")) for u in api_users if u.get("username") or u.get("login")]
    # Sinon filesystem
    base = Path("/var/www")
    if base.exists():
        for d in base.iterdir():
            if d.is_dir() and (d / "data").exists() and not d.name.startswith("."):
                users.append(d.name)
    return users


def collect_fastpanel_backups() -> list:
    """Backups FastPanel2 via mogwai (CLI officiel). mogwai n'expose que les PLANS de
    sauvegarde (pas l'historique des fichiers — ceux-ci partent sur le compte distant, ex.
    un NAS distant en FTP). On remonte donc l'état de chaque plan : nom, planification, périmètre
    (sites/bases), activé ?, dernière exécution. Un plan activé jamais exécuté est signalé.
    La forme de chaque source est un POINT D'ÉVOLUTION (points/EC_fp_formes.py)."""
    now = datetime.now().isoformat()

    # [FP1] mogwai backup list --json : la source fiable des plans de sauvegarde
    raw = _mogwai(["backup", "list", "--json"], timeout=15)
    plans = []
    if raw:
        try:
            plans = json.loads(raw)
        except Exception:
            plans = []
    # owner (username) via la sortie tabulaire (le JSON ne donne que owner_id)
    owners = {}
    try:
        for r in _mogwai_parse_table(_mogwai(["backup", "list"], timeout=15)):
            oid = r.get("ID") or r.get("id")
            if oid:
                owners[str(oid)] = r.get("OWNER") or r.get("owner") or ""
    except Exception:
        pass
    # NB : mogwai ne renseigne pas toujours last_run_time/executed_at même quand les
    # sauvegardes tournent (elles partent sur le compte distant, ex. un NAS distant en FTP).
    # On ne crie donc PAS au loup : un plan activé = "actif", point.
    backups = _fp_formes({"op": "backups_plans", "plans": plans, "owners": owners, "now": now})
    if backups:
        return backups

    # [FP2] Repli API (si un jour exposée)
    backups = _fp_formes({"op": "backups_api", "api_backups": _fp_api_get_list("/api/backup/list?filter[limit]=100"), "now": now})
    if backups:
        return backups

    # [FS] Repli : scan répertoire backups FP2 (cas backups locaux)
    fichiers = []
    for bdir in ["/var/backups/fastpanel2", "/var/backups/fastpanel",
                 "/var/www/fastuser/data/backups"]:
        bd = Path(bdir)
        if not bd.exists():
            continue
        for f in sorted(bd.rglob("*.tar.gz"), key=lambda x: x.stat().st_mtime, reverse=True)[:20]:
            try:
                stat = f.stat()
                fichiers.append([list(f.parts), stat.st_size, datetime.fromtimestamp(stat.st_mtime).isoformat()])
            except Exception:
                pass
    return _fp_formes({"op": "backups_fichiers", "fichiers": fichiers, "now": now})


def collect_fastpanel_dns() -> list:
    """[FP1→FP2] Enregistrements DNS FP2 : mogwai → API /api/dns/domains."""
    now = datetime.now().isoformat()
    records = []
    if not _fp_available():
        return []

    # [FP1] mogwai : liste les zones DNS
    zones_out = _mogwai(["dns", "list"], timeout=10)
    if not zones_out:
        # Essayer l'ancien nom de commande
        zones_out = _mogwai(["domains", "list"], timeout=10)

    # [FP2] API — endpoint correct : GET /api/dns/domains
    dns_domains = _fp_api_get_list("/api/dns/domains")
    for zone in dns_domains:
        zone_name = zone.get("name", "")
        zone_id   = zone.get("id")
        if not zone_name or not zone_id:
            continue
        # GET /api/dns/domain/{id}/records
        zone_records = _fp_api_get_list(f"/api/dns/domain/{zone_id}/records")
        for rec in zone_records:
            records.append({
                "zone":       zone_name,
                "type":       rec.get("type", "A"),
                "name":       rec.get("name", "@"),
                "value":      rec.get("data", rec.get("value", "")),
                "ttl":        int(rec.get("ttl", 3600)),
                "last_check": now,
            })
    return records


def collect_fastpanel_php_versions() -> list:
    """PHP versions : scan binaires système (la plus fiable sur tout serveur)."""
    now = datetime.now().isoformat()
    versions, seen = [], set()

    # [FP2] API tentative
    api_php = _fp_api_get_list("/api/php/versions")
    for p in api_php:
        ver = str(p.get("version", p.get("php_version", "")))
        if ver and ver not in seen:
            seen.add(ver)
            versions.append({
                "version":      ver,
                "full_version": p.get("full_version", ver),
                "path":         p.get("path", f"/usr/sbin/php-fpm{ver}"),
                "active":       1 if p.get("enabled", p.get("active", True)) else 0,
                "last_check":   now,
            })
    if versions:
        return versions

    # [FS] Scan binaires système — toujours fiable
    for ver in ["8.4","8.3","8.2","8.1","8.0","7.4","7.3","7.2"]:
        for bin_path in [f"/usr/sbin/php-fpm{ver}", f"/usr/bin/php{ver}",
                         f"/usr/local/bin/php{ver}"]:
            if Path(bin_path).exists() and ver not in seen:
                seen.add(ver)
                full = run_cmd([f"php{ver}", "-r", "echo PHP_VERSION;"], timeout=3)
                versions.append({
                    "version":      ver,
                    "full_version": full.strip() or ver,
                    "path":         bin_path,
                    "active":       1,
                    "last_check":   now,
                })
                break
    return versions


_CRON_RUN_RE = re.compile(r"CRON\[\d+\]:\s*\((?P<user>[^)]+)\)\s+CMD\s+\((?P<cmd>.*)\)\s*$")


def _cron_run_lookup(runs: dict, user: str, command: str) -> str:
    """Dernière exécution d'une commande de crontab. Le calcul est un POINT D'ÉVOLUTION : points/EC_cron_derniere.py (le dictionnaire à clés couples voyage en liste)."""
    return _point("cron_derniere", {"runs": [[u, c, ts] for (u, c), ts in runs.items()], "user": user, "command": command})["valeur"]


def _cron_last_runs() -> dict:
    """{(utilisateur, commande) -> dernier horodatage d'exécution}.

    `last_run` était écrit en dur à "" : aucune exécution n'était jamais
    enregistrée, donc impossible de détecter qu'un cron avait cessé de tourner.
    On lit le journal système, seule source de vérité sur ce qui s'est réellement
    exécuté. journalctl d'abord (systemd), repli sur /var/log/syslog."""
    out = {}
    txt = run_cmd("journalctl -u cron --since '-14 days' --no-pager -o short-iso 2>/dev/null | tail -4000",
                  timeout=25)
    if not txt.strip():
        txt = run_cmd("grep -h CRON /var/log/syslog /var/log/syslog.1 2>/dev/null | tail -4000", timeout=20)
    for line in txt.splitlines():
        m = _CRON_RUN_RE.search(line)
        if not m:
            continue
        # Horodatage en tête de ligne : ISO avec journalctl -o short-iso,
        # « Aug  5 22:01:03 » avec syslog. On normalise en 'YYYY-MM-DD HH:MM'.
        ts = ""
        iso = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", line)
        if iso:
            ts = "%s %s" % (iso.group(1), iso.group(2))
        else:
            sysl = re.match(r"^(\w{3})\s+(\d{1,2})\s+(\d{2}:\d{2})", line)
            if sysl:
                try:
                    mon = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul",
                           "Aug", "Sep", "Oct", "Nov", "Dec"].index(sysl.group(1)) + 1
                    y = datetime.now().year
                    d = datetime(y, mon, int(sysl.group(2)))
                    # Une date future signifie que la ligne date de l'an dernier
                    # (syslog n'écrit pas l'année).
                    if d > datetime.now() + timedelta(days=1):
                        d = d.replace(year=y - 1)
                    ts = "%s %s" % (d.strftime("%Y-%m-%d"), sysl.group(3))
                except Exception:
                    continue
        if not ts:
            continue
        key = (m.group("user").strip(), m.group("cmd").strip()[:300])
        if ts > out.get(key, ""):
            out[key] = ts
    return out


def collect_fastpanel_crons() -> list:
    """[FP7] Crons FP2 : /var/spool/cron/crontabs/<user> pour chaque user FP2,
    enrichis de leur DERNIÈRE EXÉCUTION réelle lue dans le journal système.
    La forme (lecture d'une crontab, rattachement à la dernière exécution) est un POINT D'ÉVOLUTION (points/EC_fp_formes.py)."""
    now = datetime.now().isoformat()
    jobs = []
    if not _fp_available():
        return []
    try:
        runs = _cron_last_runs()
    except Exception as e:
        print("[FP7] lecture des exécutions cron impossible : %s" % e, file=sys.stderr)
        runs = {}
    runs_liste = [[u, c, ts] for (u, c), ts in runs.items()]          # un dictionnaire à clés couples voyage en liste

    fp_users = _fp_get_fp2_usernames()
    # Toujours inclure root et fastuser
    for special in ["root", "fastuser"]:
        if special not in fp_users:
            fp_users.append(special)

    # [FP7] Lecture des crontabs par utilisateur
    spool = Path("/var/spool/cron/crontabs")
    for user in fp_users:
        cron_file = spool / user
        if cron_file.exists():
            try:
                jobs.extend(_fp_formes({"op": "crons_crontab", "user": user, "texte": cron_file.read_text(errors="replace"), "runs": runs_liste, "now": now}))
            except Exception:
                pass

    # [FP2] API tentative pour les crons gérés par FP2
    jobs.extend(_fp_formes({"op": "crons_api", "api_crons": _fp_api_get_list("/api/cron/list?filter[limit]=500"), "runs": runs_liste, "now": now}))

    return jobs


def collect_fastpanel_services() -> list:
    """[FS] Services gérés par FP2 : systemctl pour les services standard."""
    now = datetime.now().isoformat()
    svcs = []
    # Services connus gérés par FP2
    fp2_services = [
        "nginx", "apache2", "httpd",
        "mysql", "mariadb", "postgresql",
        "postfix", "dovecot", "exim4",
        "bind9", "named", "powerdns", "pdns",
        "redis-server", "redis",
        "fail2ban",
        "proftpd", "vsftpd", "pure-ftpd",
        "fastpanel2",
        "php8.4-fpm", "php8.3-fpm", "php8.2-fpm",
        "php8.1-fpm", "php8.0-fpm", "php7.4-fpm",
        "memcached", "rabbitmq-server",
    ]

    # [FP2] API tentative
    api_svcs = _fp_api_get_list("/api/service/list")
    if api_svcs:
        return _sys_formes("services_api", liste=api_svcs, now=now)

    # [FS] systemctl fallback — SEULES LES UNITÉS INSTALLÉES (19-09). `is-active` répond « inactive »
    # pour une unité qui n'existe pas : 19 des 28 noms de la liste n'étaient pas installés sur la
    # machine, et l'écran les comptait « tombés », avec un bouton « démarrer » sur du vide.
    etats = []
    for svc in fp2_services:
        charge = run_cmd(f"systemctl show {svc} -p LoadState --value 2>/dev/null").strip()
        if charge != "loaded":
            continue
        etats.append([svc, run_cmd(f"systemctl is-active {svc} 2>/dev/null").strip()])
    return _sys_formes("services_systemctl", etats=etats, now=now)


def collect_active_sessions():
    """Sessions ouvertes : who, puis les connexions SSH établies (ss), puis last en repli. La forme est un POINT D'ÉVOLUTION (points/EC_sys_formes.py)."""
    now = datetime.now().isoformat()
    sessions = _sys_formes("sessions_base", who=run_cmd("who --ips 2>/dev/null || who"),
                           ss=run_cmd("ss -tnp state established 'sport = :22'"), now=now)
    if not sessions:
        sessions = _sys_formes("sessions_last", last=run_cmd("last -n 20 -F 2>/dev/null | grep -v reboot | grep still"), now=now)
    return sessions


def collect_sessions_detaillees():
    """Les sessions ouvertes (collect_active_sessions, dont la forme ne change pas), avec pour chacune son terminal, son inactivité, ce qu'elle fait,
    comment elle s'est identifiée et ce que l'on sait de son adresse. Si le détail ne se lit pas, les sessions restent, sans lui."""
    sessions = collect_active_sessions()
    try:
        acceptes, cles, refus = _ssh_connu()
        sessions = _releves.enrichir_sessions(sessions, _releves.sessions_w(run_cmd(["w", "-h", "-i"], timeout=5) or "") if _qui("w") else [], acceptes, cles, refus)
    except Exception as e:
        print("[SESSIONS] détail indisponible : %s" % e, file=sys.stderr)
    return sessions


_SSH_CONNU = {"t": 0.0, "v": ([], {}, {})}


def _fichiers_cles() -> list:
    """Les fichiers authorized_keys des comptes de la machine (trente au plus)."""
    out = []
    try:
        for ligne in Path("/etc/passwd").read_text().splitlines():
            p = ligne.split(":")
            if len(p) >= 6 and p[5]:
                f = Path(p[5]) / ".ssh" / "authorized_keys"
                if f.is_file() and str(f) not in out:
                    out.append(str(f))
    except Exception:
        pass
    return out[:30]


def _ssh_connu() -> tuple:
    """(connexions SSH réussies sur 30 jours, commentaire des clés autorisées par empreinte, tentatives refusées dans l'heure par adresse).
    Relu toutes les dix minutes au plus : la passe rapide des sessions n'interroge pas le journal à chaque fois."""
    if _SSH_CONNU["t"] and time.monotonic() - _SSH_CONNU["t"] < 600:
        return _SSH_CONNU["v"]
    journal = ""
    if _qui("journalctl"):
        journal = run_cmd(["journalctl", "-u", "ssh", "-u", "sshd", "--since", "-30d", "-g", "^Accepted ", "-o", "short-iso", "--no-pager", "-q"], timeout=40) or ""
    cles = _releves.cles_connues([run_cmd(["ssh-keygen", "-lf", f], timeout=5) or "" for f in _fichiers_cles()]) if _qui("ssh-keygen") else {}
    refus = {}
    for ip in _ssh_echecs_1h():
        refus[ip] = refus.get(ip, 0) + 1
    _SSH_CONNU["v"], _SSH_CONNU["t"] = (_releves.acceptes(journal), cles, refus), time.monotonic()
    return _SSH_CONNU["v"]


def collect_ssh_logins() -> list:
    """Les connexions SSH réussies des trente derniers jours, regroupées par compte, adresse et clé."""
    now = datetime.now().isoformat()
    acceptes, cles, _refus = _ssh_connu()
    return [dict(g, last_check=now) for g in _releves.connexions(acceptes, cles)]


def collect_open_ports():
    """Ports à l'écoute : ss, puis netstat en repli. La forme est un POINT D'ÉVOLUTION (points/EC_sys_formes.py)."""
    now = datetime.now().isoformat()
    ports = _sys_formes("ports_ss", sortie=run_cmd("ss -tulnp 2>/dev/null"), now=now)
    if not ports:
        ports = _sys_formes("ports_netstat", sortie=run_cmd("netstat -tulnp 2>/dev/null"), now=now)
    return ports


def collect_web_sites():
    sites = []
    now   = datetime.now().isoformat()
    seen  = set()

    def add_site(domain, ssl, server_type, doc_root="", php="", ip=""):
        domain = domain.strip().lower().rstrip(".")
        # « server_name --; » ou « _ » : des attrape-tout, pas des sites (le faux site « -- » d'Orion, 08-10)
        if not domain or domain in seen or not _nom_de_site_valide(domain):
            return
        seen.add(domain)
        sites.append({"domain": domain, "ssl_enabled": 1 if ssl else 0,
                      "server_type": server_type, "php_version": php,
                      "document_root": doc_root, "status": "active", "listen_ip": ip,
                      "last_check": now})

    # /etc/nginx/fastpanel2-sites : les sites ACTIFS de FastPanel 2 (un dossier par utilisateur). Il manquait :
    # coffre, app, search… n'existaient pas pour le sensorium (08-10). Les « .includes » et leurs copies
    # (.bak, .avant-…) ne déclarent pas de site : seuls les .conf sont lus là-dedans.
    nginx_dirs = ["/etc/nginx/sites-enabled", "/etc/nginx/conf.d",
                  "/etc/nginx/vhosts.d", "/usr/local/fastpanel2/etc/nginx", "/etc/nginx/fastpanel2-sites"]
    for ndir in nginx_dirs:
        p = Path(ndir)
        if not p.exists():
            continue
        for conf in p.rglob("*"):
            if not conf.is_file():
                continue
            if ndir.endswith("fastpanel2-sites") and conf.suffix != ".conf":
                continue
            try:
                for domain, ssl, root, ip in _sys_formes("sites_nginx", contenu=conf.read_text(errors="replace")):
                    add_site(domain, ssl, "nginx", root, ip=ip)
            except Exception:
                pass

    apache_dirs = ["/etc/apache2/sites-enabled", "/etc/httpd/conf.d",
                   "/etc/apache2/vhosts.d"]
    for adir in apache_dirs:
        p = Path(adir)
        if not p.exists():
            continue
        for conf in p.rglob("*.conf"):
            try:
                for domain, ssl, root in _sys_formes("sites_apache", contenu=conf.read_text(errors="replace")):
                    add_site(domain, ssl, "apache", root)
            except Exception:
                pass

    # LE SITE RÉPOND-IL ? Le statut était « active » par principe, jamais mesuré. Sondé ici, en parallèle.
    if sites:
        with ThreadPoolExecutor(max_workers=8) as ex:
            def _sonde_confirmee(st):
                # Un 502/503 ou un silence peut être l'instant d'un redémarrage (un déploiement redémarre
                # l'application ET le collecteur) : revérifié 3 s plus tard avant d'être une alerte (08-10).
                c = _sonde_http(st["domain"], st.get("listen_ip") or "")
                for attente in (3, 12):       # un redémarrage d'application dure une quinzaine de secondes
                    if c not in ("000", "502", "503", "504"):
                        break
                    time.sleep(attente)
                    c = _sonde_http(st["domain"], st.get("listen_ip") or "")
                return c
            for site, code in zip(sites, ex.map(_sonde_confirmee, sites)):
                code = str(code) if code and str(code).isdigit() else "000"      # une sonde sans réponse lisible (None, vide) vaut « ne répond pas », pas une panne du capteur
                site["http_code"] = code
                # `status` reste « active » (le site est déclaré) : l'écran Sites et le tableau de bord le lisent
                # ainsi. La MESURE va dans sa propre colonne.
                site["reponse"] = "répond" if code != "000" and int(code) < 500 else ("erreur %s" % code if code != "000" else "ne répond pas")
    return sorted(sites, key=lambda x: x["domain"])


def collect_cms_sites() -> list:
    """Le CMS de chaque site dont on connaît la racine (table web_sites) : type et version, lus dans les fichiers du site.
    La table cms_sites existait depuis toujours et rien ne la remplissait : l'écran Sites disait « CMS inconnu » pour tous.
    Les LECTURES sont ici, bornées : seuls les chemins que la forme demande, jamais hors de la racine du site (un lien symbolique qui en sort est ignoré),
    8 Ko au plus par fichier, et il n'en sort qu'un numéro de version. Ni les identifiants de base ni le contenu d'un fichier de configuration ne sont lus.
    La reconnaissance est un POINT D'ÉVOLUTION (points/EC_sys_formes.py)."""
    now = datetime.now().isoformat()
    conn = get_conn()
    try:
        lignes = [(r[0], r[1]) for r in conn.execute("SELECT domain, document_root FROM web_sites WHERE document_root IS NOT NULL AND document_root != ''")]
    finally:
        conn.close()
    if not lignes:
        return []
    marq = _sys_formes("cms_marqueurs")
    vus, sortie = {}, []
    for domaine, racine in lignes:
        try:
            base = os.path.realpath(str(racine))
            if base in ("", os.sep) or not os.path.isdir(base):
                continue
            if base not in vus:
                def dedans(rel, base=base):
                    p = os.path.realpath(os.path.join(base, rel))
                    return p if p.startswith(base + os.sep) else None
                presents, textes = [], {}
                for rel in marq["presence"]:
                    p = dedans(rel)
                    if p and os.path.exists(p):
                        presents.append(rel)
                for rel in marq["lecture"]:
                    p = dedans(rel)
                    if p and rel in presents and os.path.isfile(p):
                        try:
                            with open(p, "r", encoding="utf-8", errors="replace") as f:
                                textes[rel] = f.read(8192)
                        except OSError:
                            pass
                vus[base] = (presents, textes)
            presents, textes = vus[base]
            c = _sys_formes("cms_site", domaine=domaine, chemin=base, presents=presents, textes=textes, now=now) if presents else None
            if c:
                sortie.append(c)
        except Exception as e:
            print("[CMS] %s : %s" % (domaine, e), file=sys.stderr)
    return sortie


def collect_ssl_certificates():
    """Certificats : ceux que déclarent nginx et apache, puis ceux de certbot. Les LECTURES (fichiers, openssl) restent ici ; la forme est un POINT D'ÉVOLUTION (points/EC_sys_formes.py)."""
    certs = []
    now   = datetime.now().isoformat()
    # openssl date l'échéance en GMT : les jours restants se comptent contre l'heure UTC. Contre l'heure locale (Paris : +1 ou +2 h),
    # un certificat se déclarait parfois un jour trop tôt ou trop tard. `last_check` reste en heure locale, comme les autres tables.
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    seen_paths = set()

    def parse_cert(cert_path, hint_domain=""):
        cert_path = cert_path.strip().strip('"\'')
        if not cert_path or cert_path in seen_paths:
            return None
        if not Path(cert_path).exists():
            return None
        seen_paths.add(cert_path)
        out = run_cmd(f"openssl x509 -in {shlex.quote(cert_path)} -noout -enddate -subject -issuer -ext subjectAltName 2>/dev/null")
        if not out:
            return None
        r = _sys_formes("certificat", sortie=out, chemin=cert_path, indice=hint_domain, now=now_utc)
        if r:
            r["last_check"] = now
            # TOUS les noms du certificat : le point n'en garde que le premier, et un site couvert par un certificat multi-domaines
            # ou par un joker n'avait pas ses jours restants (le modèle du monde les lit ici).
            r["sans"] = ",".join(sorted(set(re.findall(r"DNS:([\w.*-]+)", out))))
        return r

    # Chaque fichier de /etc/nginx une seule fois (« *.conf » puis « * » lisait tous les .conf deux fois).
    vus_conf = set()
    for conf in list(Path("/etc/nginx").rglob("*.conf")) + list(Path("/etc/nginx").rglob("*")):
        if str(conf) in vus_conf:
            continue
        vus_conf.add(str(conf))
        try:
            decl = _sys_formes("certificats_nginx", contenu=conf.read_text(errors="replace"))
            for cp in decl["chemins"]:
                r = parse_cert(cp, decl["indice"])
                if r: certs.append(r)
        except Exception:
            pass

    for apache_dir in ["/etc/apache2/sites-enabled", "/etc/httpd/conf.d"]:
        for conf in Path(apache_dir).rglob("*.conf") if Path(apache_dir).exists() else []:
            try:
                decl = _sys_formes("certificats_apache", contenu=conf.read_text(errors="replace"))
                for cp in decl["chemins"]:
                    r = parse_cert(cp, decl["indice"])
                    if r: certs.append(r)
            except Exception:
                pass

    certbot_dir = Path("/etc/letsencrypt/live")
    if certbot_dir.exists():
        for domain_dir in certbot_dir.iterdir():
            cert_file = domain_dir / "cert.pem"
            if cert_file.exists():
                r = parse_cert(str(cert_file), domain_dir.name)
                if r: certs.append(r)

    return sorted(certs, key=lambda x: (x.get("days_left") is None, x.get("days_left") or 0))


def collect_failed_units():
    """Collecte les unités systemd en échec. Gère le bullet '●' en début de ligne."""
    units = []
    now = datetime.now().isoformat()
    if not _qui("systemctl"):
        return []                       # sans systemd, pas d'unités en échec (collect_services_sans_systemd prend le relais)
    # strict : une commande qui échoue ou expire LÈVE (le relevé est noté en panne et la table garde son dernier état) ; avant, elle
    # rendait [] et la table « unités en échec » se vidait : le modèle du monde affichait « 0 » à l'instant même de la panne.
    out = run_cmd_strict("systemctl list-units --type=service --state=failed --no-legend --no-pager")
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        # Systemctl peut préfixer avec ● • ○ * - → l'ignorer
        BULLETS = {"●", "•", "○", "*", "-", "✗", "x"}
        idx = 1 if parts[0] in BULLETS else 0
        if len(parts) <= idx:
            continue
        unit = parts[idx]
        # Ignorer les lignes d'en-tête ou de résumé
        if unit.lower() in ("unit", "load", "active", "sub", "description", "listed"):
            continue
        # Description = tout ce qui est après les 4 colonnes (unit load active sub)
        desc_start = idx + 4
        desc = " ".join(parts[desc_start:]) if len(parts) > desc_start else ""
        units.append({
            "unit": unit,
            "active_state": "failed",
            "description": desc,
            "journal": _journal_court(unit),
            "last_check": now
        })
    return units


def _journal_court(unite: str, lignes: int = 3) -> str:
    """Les dernières lignes du journal d'une unité : ce qu'elle a dit en tombant."""
    if not _qui("journalctl"):
        return ""
    return "\n".join(l[:240] for l in (run_cmd_ex(["journalctl", "-u", unite, "-n", str(lignes), "-o", "cat", "--no-pager", "-q"], timeout=8)[1] or "").splitlines()[-lignes:])


def collect_fail2ban_banned():
    banned = []
    now = datetime.now().isoformat()
    if not _qui("fail2ban-client"):
        return []                       # pas de fail2ban : personne n'est banni
    out = run_cmd_strict("fail2ban-client status")      # démon arrêté ou droits refusés : une panne, pas « aucune adresse bannie »
    if not out:
        return []
    jail_m = re.search(r"Jail list:\s*(.+)", out)
    if not jail_m:
        return []
    jails = [j.strip() for j in jail_m.group(1).split(",") if j.strip()]
    for jail in jails:
        status = run_cmd_strict(f"fail2ban-client status {shlex.quote(jail)}")
        if not status:
            continue
        ips_m = re.search(r"Banned IP list:\s*(.*)", status)
        if not ips_m:
            continue
        ip_list = ips_m.group(1).strip()
        if not ip_list:
            continue
        for ip in ip_list.split():
            ip = ip.strip()
            if re.match(r"[\d.a-fA-F:]+", ip):
                banned.append({"jail": jail, "ip": ip, "banned_at": now, "last_check": now})
    return banned


def collect_tailscale_peers():
    data = run_json(["tailscale", "status", "--json"], None, timeout=10)
    if data:
        try:
            peers = []
            for k, v in (data.get("Peer") or {}).items():
                dns_name = v.get("DNSName", "")
                name = dns_name.split(".")[0] or k[:8]
                ts_ips = v.get("TailscaleIPs", [])
                ts_ip = ts_ips[0] if ts_ips else ""
                vu = str(v.get("LastSeen") or "")
                peers.append({
                    "name": name, "tailscale_ip": ts_ip,
                    "online": 1 if v.get("Online") else 0,
                    # « 0001-01-01 » : Tailscale ne date pas un appareil en ligne. L'étiquette serveur dit
                    # qu'une absence est une panne ; sans elle, un téléphone éteint n'en est pas une.
                    "last_seen": "" if vu.startswith("0001") else vu[:19],
                    "dns_name": dns_name + ("|serveur" if "tag:server" in (v.get("Tags") or []) else "") + ("|mobile" if str(v.get("OS") or "").lower() in ("ios", "android") else ""),
                    "last_check": datetime.now().isoformat(),
                })
            return peers
        except Exception:
            pass
    return []


def collect_oom_events():
    out = run_cmd("dmesg -T 2>/dev/null | grep -iE 'Out of memory|Kill process|oom_kill|oom-kill:' | tail -40")
    events = []
    now = datetime.now().isoformat()
    services = _releves.oom_services([l for l in out.splitlines() if "oom-kill:" in l])        # « oom-kill:… task_memcg=… pid=… » : le service du processus, dit par le noyau
    for line in [l for l in out.splitlines() if "oom-kill:" not in l][-20:]:
        ts_match = re.search(r'\[([A-Za-z]+\s+[A-Za-z]+\s+\d+\s+[\d:]+\s+\d+)\]', line)
        ts = ts_match.group(1) if ts_match else now
        proc_match = re.search(r'Kill(?:ing)?\s+process\s+\d+\s+\(([^)]+)\)', line, re.IGNORECASE)
        if not proc_match:
            proc_match = re.search(r'Killed process \d+ \(([^)]+)\)', line, re.IGNORECASE)
        process = proc_match.group(1) if proc_match else "unknown"
        mem_match = re.search(r'total-vm:(\d+)kB', line)
        mem_mb = round(int(mem_match.group(1)) / 1024) if mem_match else 0
        if not mem_mb:
            mem_match2 = re.search(r'anon-rss:(\d+)kB', line)
            mem_mb = round(int(mem_match2.group(1)) / 1024) if mem_match2 else 0
        # dmesg garde ses OOM jusqu'au redémarrage : sans leur date, un OOM d'il y a trois semaines pénalisait
        # encore le score de santé (08-10). « recent » = dans les dernières 24 h.
        recent = 0
        try:
            quand = datetime.strptime(" ".join(str(ts).split()), "%a %b %d %H:%M:%S %Y")
            recent = 1 if datetime.now() - quand < timedelta(hours=24) else 0
        except Exception:
            recent = 0 if ts_match else 1
        pid = re.search(r"Kill(?:ed|ing)?\s+process\s+(\d+)", line, re.IGNORECASE)
        events.append({"ts": ts, "killed_process": process[:80],
                       "memory_used_mb": mem_mb, "recent": recent, "service": services.get(pid.group(1), "") if pid else "", "last_check": now})
    return events


def collect_docker_containers():
    # Docker, ou Podman là où Docker n'est pas (RHEL, Fedora) : même format de sortie (08-10).
    moteur = "docker" if _qui("docker") else ("podman" if _qui("podman") else "")
    if not moteur:
        return []
    out = run_cmd(moteur + " ps -a --format '{{.Names}}|{{.Status}}|{{.Image}}' 2>/dev/null")
    containers = []
    for line in out.splitlines():
        parts = line.split("|")
        if len(parts) >= 3 and not parts[0].endswith(".avant-maj"):                 # l'ancien conteneur qu'une mise à jour garde, arrêté, pour revenir en arrière
            containers.append({"name": parts[0], "status": parts[1], "image": parts[2],
                               "last_check": datetime.now().isoformat()})
    try:
        fiches = _fiches_conteneurs(moteur) if containers else {}
    except Exception as e:
        fiches = {}
        print("[DOCKER] fiches indisponibles : %s" % e, file=sys.stderr)
    for c in containers:                                   # toutes les lignes portent les mêmes colonnes, fiche lue ou non
        f = fiches.get(c["name"]) or {}
        for cle, vide in _CONTENEUR_VIDE.items():
            v = f.get(cle, vide)
            c[cle] = json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v
        m = _MAJ_IMAGES.get(f.get("ref") or "") or {}
        connue = bool(m) and m.get("image") == f.get("image_id")                    # une vérification faite sur une autre image (celle d'avant la mise à jour) ne dit plus rien
        c["maj"], c["maj_vue"] = (m.get("etat", ""), m.get("vu", "")) if connue else ("", "")
    return containers


_CONTENEUR_VIDE = {"ident": "", "state": "", "sante": "", "demarre": "", "redemarrages": 0, "politique": "", "reseau": "", "ip": "", "ports": "[]", "volumes": "[]",
                   "compose": "", "taille_mo": 0, "created": "", "distribution": "", "ref": "", "image_id": ""}
_MAJ_IMAGES = {}                 # référence d'image -> {etat, vu, image} : ce que dit son registre, relu une fois par jour par _verifier_maj_images
_DISTRIBUTIONS = {}              # par identifiant d'image : une image ne change pas de système, on ne le lui redemande pas


def _fiches_conteneurs(moteur: str) -> dict:
    """{nom: fiche} de tous les conteneurs, en deux appels (conteneurs, images). Les variables d'environnement d'un conteneur passent en mémoire
    et ne sont jamais gardées : la forme (CN_releves_machine.conteneurs) ne les lit pas."""
    ids = (run_cmd_strict([moteur, "ps", "-aq", "--no-trunc"], timeout=10) or "").split()
    if not ids:
        return {}
    inspects = run_json([moteur, "inspect"] + ids, [], timeout=30)
    if not isinstance(inspects, list):
        return {}
    ids_images = sorted({str(c.get("Image") or "") for c in inspects if isinstance(c, dict) and c.get("Image")})
    images = _releves.images(run_json([moteur, "image", "inspect"] + ids_images, [], timeout=30)) if ids_images else {}
    par_id = {}
    for c in inspects:
        if not isinstance(c, dict):
            continue
        nom, image = str(c.get("Name") or "").lstrip("/"), str(c.get("Image") or "")
        if nom and c.get("Id"):
            par_id[str(c["Id"])] = nom
        if nom and image and image not in _DISTRIBUTIONS and (c.get("State") or {}).get("Running"):
            _DISTRIBUTIONS[image] = _releves.distribution(run_cmd_ex([moteur, "exec", nom, "cat", "/etc/os-release"], timeout=8)[1])
    _CONTENEURS_PAR_ID.clear()
    _CONTENEURS_PAR_ID.update(par_id)
    return _releves.conteneurs(inspects, images, _DISTRIBUTIONS)


def _empreinte_distante(ref: str, delai: int = 8) -> str:
    """L'empreinte que le registre publie AUJOURD'HUI pour cette référence (dépôt:étiquette), lue sans rien télécharger : une requête HEAD sur le manifeste, avec le jeton
    anonyme que le registre demande pour une lecture. '' quand on ne sait pas (registre privé, muet, référence épinglée). Seul le nom de l'image sort de la machine."""
    import urllib.error
    import urllib.request
    r = _releves.reference_image(ref)
    if not r:
        return ""
    url = "https://%s/v2/%s/manifests/%s" % (r["registre"], r["depot"], r["etiquette"])
    accepte = ("application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
               "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json")

    def demander(jeton=""):
        entetes = {"Accept": accepte, "User-Agent": "sensorium"}
        if jeton:
            entetes["Authorization"] = "Bearer " + jeton
        return urllib.request.urlopen(urllib.request.Request(url, method="HEAD", headers=entetes), timeout=delai)

    try:
        try:
            rep = demander()
        except urllib.error.HTTPError as e:
            defi = _releves.defi_bearer(e.headers.get("WWW-Authenticate", "")) if e.code == 401 else {}
            if not defi.get("realm", "").startswith("https://"):
                return ""
            question = defi["realm"] + "?" + "&".join("%s=%s" % (k, urllib.request.quote(v, safe="")) for k, v in (("service", defi.get("service", "")), ("scope", defi.get("scope") or "repository:%s:pull" % r["depot"])) if v)
            jeton = json.loads(urllib.request.urlopen(urllib.request.Request(question, headers={"User-Agent": "sensorium"}), timeout=delai).read().decode("utf-8", "replace"))
            rep = demander(str(jeton.get("token") or jeton.get("access_token") or ""))
        empreinte = rep.headers.get("Docker-Content-Digest", "")
        return empreinte if re.fullmatch(r"sha256:[0-9a-f]{64}", empreinte or "") else ""
    except Exception:
        return ""


def _verifier_maj_images(age_max_s: int = 72000) -> int:
    """Pour l'image de chaque conteneur, demande à son registre si une plus récente est publiée ; une fois par jour au plus par image. Rend le nombre d'images interrogées."""
    moteur = "docker" if _qui("docker") else ("podman" if _qui("podman") else "")
    if not moteur:
        return 0
    faits = 0
    for ligne in sorted(set((run_cmd([moteur, "ps", "-a", "--no-trunc", "--format", "{{.Image}}|{{.Names}}"], timeout=15) or "").splitlines())):
        ref, _, nom = ligne.partition("|")
        if not ref or nom.endswith(".avant-maj") or not _releves.reference_image(ref):
            continue
        infos = run_json([moteur, "image", "inspect", ref], [], timeout=15)
        locale = _releves.images(infos if isinstance(infos, list) else [])
        ident = next(iter(locale), "")
        avant = _MAJ_IMAGES.get(ref) or {}
        if avant.get("image") == ident and time.time() - avant.get("t", 0) < age_max_s:
            continue
        etat = _releves.etat_maj(_empreinte_distante(ref), (locale.get(ident) or {}).get("empreintes"))
        faits += 1
        if etat or not avant.get("etat") or avant.get("image") != ident:           # un registre muet aujourd'hui n'efface pas ce qu'il a dit hier de la même image
            _MAJ_IMAGES[ref] = {"etat": etat, "vu": datetime.now().isoformat()[:16], "image": ident, "t": time.time()}
        else:
            avant["t"] = time.time()
    return faits


def collect_reverse_proxies() -> list:
    """Chaque renvoi de nginx vers un service local (nom public, chemin, port visé) : c'est lui qui dit par quel nom un conteneur ou un service
    se joint de l'extérieur. Strict : une lecture qui échoue garde la table en l'état, une configuration sans renvoi la vide."""
    if not _qui("nginx"):
        return []
    texte = _nginx_texte()
    if not texte:
        raise RuntimeError("configuration de nginx illisible")
    now = datetime.now().isoformat()
    return [dict(l, last_check=now) for l in _releves.proxys_nginx(texte)]


NGINX_CONF = ("/etc/nginx/nginx.conf", "/usr/local/nginx/conf/nginx.conf", "/usr/local/etc/nginx/nginx.conf")


def _nginx_texte() -> str:
    """La configuration de nginx sous la forme que `nginx -T` imprime, lue dans ses fichiers : le fichier principal, puis chaque fichier inclus.
    `nginx -T` lui-même échoue depuis le collecteur, dont le système de fichiers est en lecture seule (il veut ouvrir son journal d'erreurs)."""
    import glob as _glob
    principal = next((c for c in NGINX_CONF if os.path.isfile(c)), "")
    if not principal:
        return ""
    racine = os.path.dirname(principal) + "/"
    vus, a_lire, morceaux = set(), [principal], []
    while a_lire and len(vus) < 400:
        chemin = a_lire.pop(0)
        if chemin in vus:
            continue
        vus.add(chemin)
        try:
            with open(chemin, encoding="utf-8", errors="replace") as f:
                texte = f.read()
        except OSError:
            continue
        morceaux.append("# configuration file %s:\n%s\n" % (chemin, texte))
        for motif in re.findall(r"^[ \t]*include\s+([^;#]+);", texte, re.M):
            motif = motif.strip().strip("\"'")
            a_lire.extend(f.replace(os.sep, "/") for f in sorted(_glob.glob(motif if os.path.isabs(motif) else racine + motif)) if os.path.isfile(f))
    return "".join(morceaux)


def collect_rclone_remotes():
    remotes = []
    for conf in [Path("/root/.config/rclone/rclone.conf"), Path("/etc/rclone/rclone.conf")]:
        if conf.exists():
            try:
                config = configparser.ConfigParser()
                config.read(conf)
                for section in config.sections():
                    remotes.append({"name": section,
                                    "type": config.get(section, "type", fallback="unknown"),
                                    "last_check": datetime.now().isoformat()})
            except Exception:
                pass
    return remotes


def collect_network_hosts():
    hosts = []
    now = datetime.now().isoformat()
    seen = set()
    neigh_out = run_cmd(["ip", "-j", "neigh"], timeout=5)
    if neigh_out:
        try:
            data = json.loads(neigh_out)
            for entry in data:
                state = entry.get("state", "")
                # `ip -j neigh` rend l'état en LISTE (["REACHABLE"]) : comparé comme une chaîne, aucun voisin
                # n'était jamais retenu et la table restait vide (08-10).
                if isinstance(state, list):
                    state = state[0] if state else ""
                state = str(state).lower()
                if state in ("reachable", "stale", "delay", "probe", "noarp", "permanent"):
                    ip = entry.get("dst")
                    if ip and ip not in seen:
                        seen.add(ip)
                        hosts.append({"ip": ip, "mac": entry.get("lladdr", "unknown"),
                                      "interface": entry.get("dev", "unknown"),
                                      "reachable": 1 if state == "reachable" else 0,
                                      "last_seen": now})
        except Exception:
            pass
    if not hosts:
        arp_out = run_cmd("arp -n")
        for line in arp_out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 3 and parts[2] != "incomplete":
                ip = parts[0]
                if ip not in seen:
                    seen.add(ip)
                    hosts.append({"ip": ip, "mac": parts[2],
                                  "interface": parts[4] if len(parts) > 4 else "unknown",
                                  "reachable": 1, "last_seen": now})
    return hosts


# ============================================================
# FASTPANEL2 — STATS TEMPS RÉEL
# ============================================================

def _fp_rows_to_list(rows, cols):
    result = []
    for r in rows:
        if len(r) < len(cols):
            continue
        result.append({cols[i]: r[i] for i in range(len(cols))})
    return result


def _downsample(data: list, max_points: int) -> list:
    """Réduit une série temporelle à max_points en gardant le début et la fin."""
    if len(data) <= max_points:
        return data
    step = len(data) / max_points
    return [data[int(i * step)] for i in range(max_points)]



def collect_fp_server_stat(period_hours: int = 24) -> list:
    """[FP5] Stats serveur temps-réel depuis /proc — FP2 ne stocke PAS ces données en MySQL.
    Retourne UN snapshot instantané (CPU, load, RAM, swap) à partir de /proc.
    L'historisation sur period_hours est faite par le collecteur principal qui appelle
    cette fonction à intervalles réguliers et accumule les snapshots en SQLite.
    Les LECTURES restent ici ; la forme est un POINT D'ÉVOLUTION (points/EC_sys_formes.py).
    """
    if not _fp_available():
        return []
    now_str = datetime.now().isoformat()

    # CPU depuis /proc/stat (mode snapshot — différence sur 0.2s)
    stat1 = stat2 = None
    try:
        stat1 = Path("/proc/stat").read_text()
        time.sleep(0.2)
        stat2 = Path("/proc/stat").read_text()
    except Exception:
        stat1 = stat2 = None
    loadavg = None
    try:
        loadavg = Path("/proc/loadavg").read_text()
    except Exception:
        pass
    # RAM + swap depuis /proc/meminfo (PERF[O2] : lecture partagée)
    return [_sys_formes("instantane_serveur", stat1=stat1, stat2=stat2, loadavg=loadavg, mi=_read_meminfo(), now=now_str)]


def collect_fp_process_stat(period_hours: int = 1) -> list:
    """[FP5] Top 12 processus par CPU depuis /proc/<pid>/stat — snapshot temps-réel. Les LECTURES restent ici ;
    la forme est un POINT D'ÉVOLUTION (points/EC_sys_formes.py)."""
    if not _fp_available():
        return []

    stats = []
    try:
        proc_base = Path("/proc")
        for pid_dir in proc_base.iterdir():
            if not pid_dir.name.isdigit():
                continue
            try:
                stats.append((pid_dir / "stat").read_text())
            except Exception:
                continue
    except Exception:
        pass
    uptime = None
    try:
        uptime = Path("/proc/uptime").read_text()
    except Exception:
        pass
    return _sys_formes("processus_agreges", stats=stats, uptime=uptime)


def collect_fp_disk_stat(period_hours: int = 24) -> list:
    """[FP5] I/O disques depuis /proc/diskstats — delta sur 0.5s."""
    if not _fp_available():
        return []
    now_str = datetime.now().isoformat()

    def _read_diskstats():
        try:
            texte = Path("/proc/diskstats").read_text()
        except Exception:
            return {}
        return _sys_formes("diskstats_lire", texte=texte)

    s1 = _read_diskstats()
    time.sleep(0.5)
    s2 = _read_diskstats()

    return _sys_formes("diskstats_delta", s1=s1, s2=s2, now=now_str)


def collect_fp_net_stat(period_hours: int = 24) -> list:
    """[FP5] Stats réseau depuis /proc/net/dev — delta sur 0.5s."""
    if not _fp_available():
        return []
    now_str = datetime.now().isoformat()

    def _read_netdev():
        try:
            texte = Path("/proc/net/dev").read_text()
        except Exception:
            return {}
        return _sys_formes("netdev_lire", texte=texte)

    s1 = _read_netdev()
    time.sleep(0.5)
    s2 = _read_netdev()
    return _sys_formes("netdev_delta", s1=s1, s2=s2, now=now_str)


def save_fp_stats(server, processes, disk, net):
    """Persiste les snapshots FP stats dans SQLite (fenêtre glissante de 2 jours)."""
    conn = get_conn()
    try:
        conn.execute("BEGIN")
        for table in ["fp_server_stat", "fp_process_stat", "fp_disk_stat", "fp_net_stat"]:
            conn.execute("DELETE FROM %s WHERE %s < datetime('now', 'localtime', '-%d days')"
                         % (table, _TS_SQL, RETENTION_FP_DAYS))
        if server:
            conn.executemany(
                "INSERT OR REPLACE INTO fp_server_stat "
                "(ts,cpu,la1,la5,la15,mem_used,mem_total,swap_used,swap_total) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                [(r["ts"], r["cpu"], r["la1"], r["la5"], r["la15"],
                  r["mem_used"], r["mem_total"], r["swap_used"], r["swap_total"])
                 for r in server]
            )
        if processes:
            now_iso = datetime.now().isoformat()
            conn.executemany(
                "INSERT OR REPLACE INTO fp_process_stat (ts,name,cpu,mem) VALUES (?,?,?,?)",
                [(now_iso, r["name"], r["avg_cpu"],
                  int(r.get("mem_mb", 0) * 1024 * 1024)) for r in processes]
            )
        if disk:
            conn.executemany(
                "INSERT OR REPLACE INTO fp_disk_stat "
                "(ts,device,read_bytes,write_bytes,read_iops,write_iops) "
                "VALUES (?,?,?,?,?,?)",
                [(r["ts"], r["device"], r["read_bytes"], r["write_bytes"],
                  r["read_iops"], r["write_iops"]) for r in disk]
            )
        if net:
            conn.executemany(
                "INSERT OR REPLACE INTO fp_net_stat "
                "(ts,interface,rx_bytes,tx_bytes,rx_packets,tx_packets) "
                "VALUES (?,?,?,?,?,?)",
                [(r["ts"], r["interface"], r["rx_bytes"], r["tx_bytes"],
                  r["rx_packets"], r["tx_packets"]) for r in net]
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"[FP] save_fp_stats error: {e}", file=sys.stderr)
    finally:
        conn.close()

# ============================================================
# RÉTENTION 3 NIVEAUX — Evo 2
# ============================================================
RETENTION_RAW_DAYS    = 7    # données brutes (une ligne / 30 s) → 7 jours
RETENTION_HOURLY_DAYS = 90   # agrégats horaires   → 90 jours
RETENTION_DAILY_DAYS  = 730  # agrégats journaliers → 2 ans
RETENTION_HEALTH_DAYS = 90   # score de santé (une ligne / 5 min)
RETENTION_LOG_ERRORS_DAYS = 90   # erreurs relevées dans les journaux
RETENTION_CHANGELOG_DAYS = 180   # journal des changements et corrélations : rien ne les purgeait ; l'histoire d'une mesure en lit 30 jours
RETENTION_FP_DAYS     = 28   # statistiques FastPanel (réseau, disque, processus) : trois semaines
                             # pour connaître l'habitude d'un créneau (décision du 15-09), une de marge

# UNE DATE SE COMPARE NORMALISÉE (15-09). Le collecteur écrit `datetime.now().isoformat()` :
# « 2026-09-15T16:01:32 » ; SQLite rend « 2026-09-15 19:26:05 ». Comparées comme du texte,
# « …T16:01 » < « … 19:26 » est FAUX ('T' = 0x54 > espace = 0x20) : l'agrégation horaire n'a
# agrégé AUCUNE ligne de la journée (mesuré : 0 sur 2 880) et seules passaient, après minuit, les
# heures 21 à 23 de la veille. Toute comparaison passe par cette forme, et par l'heure LOCALE —
# celle qu'écrit datetime.now().
_TS_SQL = "replace(substr(ts,1,19),'T',' ')"

# ============================================================
# ERREURS APPLICATIVES — la source de la courbe « Erreurs applicatives »
# ============================================================
# La table log_errors existait sans un seul écrivain (15-09) : la courbe restait vide et rien ne
# disait pourquoi. Toutes les 5 minutes, on lit ce qui s'est AJOUTÉ aux journaux depuis la
# dernière lecture (un curseur par fichier, qui suit la rotation) ; chaque ligne d'erreur devient
# une ligne datée de SON heure. Premier passage : on part de la fin — on ne date pas à notre place
# un historique qu'on n'a pas vu naître.
LOG_DIR = os.environ.get("CASSANDRA_LOG_DIR") or "/var/log"
LOG_ERREURS_FICHIERS = (
    # (service, fichier ou motif, ligne d'erreur → (date, niveau, message), format de la date)
    ("cassandra", LOG_DIR + "/cassandra.log",
     r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (ERROR|CRITICAL)\s+(.*)$", "%Y-%m-%d %H:%M:%S"),
    ("nginx", "/var/log/nginx/error.log",
     r"^(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}) \[(error|crit|alert|emerg)\] (.*)$", "%Y/%m/%d %H:%M:%S"),
    ("php-fpm", "/var/log/php*-fpm*.log",
     r"^\[(\d{2}-[A-Za-z]{3}-\d{4} \d{2}:\d{2}:\d{2})\] (ERROR|ALERT|CRITICAL|EMERGENCY): (.*)$", "%d-%b-%Y %H:%M:%S"),
)
LOG_ERREURS_JOURNALD = True          # erreurs du journal système (priorité err et au-dessus)
LOG_ERREURS_MAX_PAR_PASSE = 200      # lignes détaillées par source ; au-delà, une ligne de synthèse
LOG_ERREURS_LECTURE_MAX = 8 * 1024 * 1024
_NIVEAU_JOURNALD = {0: "CRITICAL", 1: "CRITICAL", 2: "CRITICAL", 3: "ERROR"}
_MOIS_ANGLAIS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _log_erreur_date(texte, fmt):
    """La date d'une ligne, rendue « AAAA-MM-JJ HH:MM:SS ». Le mois abrégé (php-fpm) est traduit à
    la main : `%b` dépend de la langue du processus."""
    try:
        if "%b" in fmt:
            for i, m in enumerate(_MOIS_ANGLAIS):
                if "-%s-" % m in texte:
                    texte = texte.replace("-%s-" % m, "-%02d-" % (i + 1))
                    break
            fmt = fmt.replace("%b", "%m")
        return datetime.strptime(texte, fmt).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log_errors_curseur(conn, source, inode, position, curseur, maintenant):
    conn.execute("INSERT OR REPLACE INTO log_errors_curseur (source, inode, position, curseur, maj) "
                 "VALUES (?,?,?,?,?)", (source, inode, position, curseur, maintenant))


def _log_errors_journald(conn, maintenant):
    """Erreurs du journal système depuis le dernier curseur. Cassandra écrit déjà dans son propre
    fichier : les lignes de son unité ne sont pas comptées deux fois."""
    import shutil as _sh
    if not _sh.which("journalctl"):
        return []
    r = conn.execute("SELECT curseur FROM log_errors_curseur WHERE source='journald'").fetchone()
    if r is None or not r["curseur"]:
        sortie = subprocess.run(["journalctl", "-n", "0", "--show-cursor", "--no-pager"],
                                capture_output=True, text=True, errors="replace", timeout=20).stdout
        m = re.search(r"cursor:\s*(\S+)", sortie or "")
        if m:
            _log_errors_curseur(conn, "journald", None, None, m.group(1), maintenant)
        return []
    p = subprocess.run(["journalctl", "-p", "err", "-o", "json", "--no-pager", "--after-cursor", r["curseur"]],
                       capture_output=True, text=True, errors="replace", timeout=30)
    par_service, dernier = {}, r["curseur"]
    for ligne in (p.stdout or "").splitlines():
        try:
            e = json.loads(ligne)
        except Exception:
            continue
        dernier = e.get("__CURSOR") or dernier
        unite = e.get("_SYSTEMD_UNIT") or ""
        if unite.startswith(UNITES_NOYAU):
            continue
        service = str(e.get("SYSLOG_IDENTIFIER") or unite or "système")[:60]
        try:
            ts = datetime.fromtimestamp(int(e.get("__REALTIME_TIMESTAMP") or 0) / 1e6).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            ts = maintenant
        try:
            niveau = _NIVEAU_JOURNALD.get(int(e.get("PRIORITY") or 3), "ERROR")
        except Exception:
            niveau = "ERROR"
        msg = e.get("MESSAGE")
        if isinstance(msg, list):
            msg = bytes(msg).decode("utf-8", "replace")
        par_service.setdefault(service, []).append((ts, service, niveau, str(msg or "")[:500]))
    _log_errors_curseur(conn, "journald", None, None, dernier, maintenant)
    return list(par_service.items())


def collect_log_errors():
    """Relève les lignes d'erreur AJOUTÉES aux journaux depuis la dernière passe. Rend le nombre de
    lignes écrites dans log_errors."""
    import glob as _glob
    conn = get_conn()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS log_errors (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, "
                     "service TEXT, level TEXT, message TEXT, count INTEGER, last_seen TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS log_errors_curseur (source TEXT PRIMARY KEY, inode INTEGER, "
                     "position INTEGER, curseur TEXT, maj TEXT)")
        maintenant = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        a_ecrire = []
        for service, motif, rx, fmt in LOG_ERREURS_FICHIERS:
            for chemin in sorted(_glob.glob(motif)):
                cle = "fichier:" + chemin
                try:
                    st = os.stat(chemin)
                except OSError:
                    continue
                r = conn.execute("SELECT inode, position FROM log_errors_curseur WHERE source=?", (cle,)).fetchone()
                if r is None:
                    _log_errors_curseur(conn, cle, st.st_ino, st.st_size, None, maintenant)
                    continue
                # Rotation : autre inode, ou fichier plus court que ce qu'on avait lu → depuis le début.
                pos = r["position"] or 0
                if r["inode"] != st.st_ino or st.st_size < pos:
                    pos = 0
                if st.st_size == pos:
                    continue
                with open(chemin, "rb") as f:
                    f.seek(pos)
                    bloc = f.read(LOG_ERREURS_LECTURE_MAX)
                fin = bloc.rfind(b"\n")
                if fin < 0:
                    continue          # une ligne en cours d'écriture : elle sera lue entière la prochaine fois
                utile = bloc[:fin + 1]
                trouvees = [(ts, service, niveau, msg) for ts, niveau, msg in
                            _sys_formes("lignes_d_erreur", rx=rx, fmt=fmt, texte=utile.decode("utf-8", "replace"), maintenant=maintenant)]
                if trouvees:
                    a_ecrire.append((service, trouvees))
                _log_errors_curseur(conn, cle, st.st_ino, pos + len(utile), None, maintenant)
        if LOG_ERREURS_JOURNALD:
            try:
                a_ecrire.extend(_log_errors_journald(conn, maintenant))
            except Exception as e:
                print(f"[LOG-ERRORS] journal système : {e}", file=sys.stderr)
        n = 0
        for service, trouvees in a_ecrire:
            detail, reste = trouvees[:LOG_ERREURS_MAX_PAR_PASSE], trouvees[LOG_ERREURS_MAX_PAR_PASSE:]
            for ts, srv, niveau, msg in detail:
                conn.execute("INSERT INTO log_errors (ts, service, level, message, count, last_seen) "
                             "VALUES (?,?,?,?,1,?)", (ts, srv, niveau, msg, maintenant))
                n += 1
            if reste:
                # Une avalanche ne noie pas la base : une ligne de synthèse porte le compte exact.
                conn.execute("INSERT INTO log_errors (ts, service, level, message, count, last_seen) "
                             "VALUES (?,?,?,?,?,?)",
                             (reste[-1][0], service, "ERROR",
                              "… et %d autres erreurs de %s dans cette passe, non détaillées" % (len(reste), service),
                              len(reste), maintenant))
                n += 1
        conn.commit()
        return n
    finally:
        conn.close()


def run_retention_vacuum():
    """[EVO2] Agrège metrics_realtime→hourly→daily et purge les données anciennes.
    Complexité : O(n) inserts GROUP BY → O(1) DELETE sur index ts.
    Doit être appelé depuis un thread daemon (opération lente sur gros volume).
    """
    conn = get_conn()
    try:
        now_iso = datetime.now().isoformat()

        # [R1] Agréger brut → horaire (résolution 1h)
        conn.execute("""
            INSERT INTO metrics_hourly
                (ts, cpu_avg, cpu_max, ram_avg, ram_max,
                 disk_avg, disk_max, swap_avg, la1_avg, la1_max)
            SELECT
                strftime('%Y-%m-%dT%H:00:00', ts),
                AVG(cpu_pct),  MAX(cpu_pct),
                AVG(ram_pct),  MAX(ram_pct),
                AVG(disk_pct), MAX(disk_pct),
                AVG(swap_pct),
                AVG(load_1m),  MAX(load_1m)
            FROM metrics_realtime
            WHERE """ + _TS_SQL + """ < strftime('%Y-%m-%d %H:00:00', 'now', 'localtime')
              AND """ + _TS_SQL + """ >= datetime('now', 'localtime', '-6 days')
            GROUP BY strftime('%Y-%m-%dT%H:00:00', ts)
            ON CONFLICT(ts) DO UPDATE SET
                cpu_avg  = excluded.cpu_avg,  cpu_max  = excluded.cpu_max,
                ram_avg  = excluded.ram_avg,  ram_max  = excluded.ram_max,
                disk_avg = excluded.disk_avg, disk_max = excluded.disk_max,
                swap_avg = excluded.swap_avg,
                la1_avg  = excluded.la1_avg,  la1_max  = excluded.la1_max
        """)

        # [R2] Agréger horaire → journalier (résolution 1j)
        conn.execute("""
            INSERT INTO metrics_daily
                (ts, cpu_avg, cpu_max, ram_avg, ram_max,
                 disk_avg, disk_max, swap_avg, la1_avg, la1_max)
            SELECT
                strftime('%Y-%m-%dT00:00:00', ts),
                AVG(cpu_avg),  MAX(cpu_max),
                AVG(ram_avg),  MAX(ram_max),
                AVG(disk_avg), MAX(disk_max),
                AVG(swap_avg),
                AVG(la1_avg),  MAX(la1_max)
            FROM metrics_hourly
            WHERE """ + _TS_SQL + """ < date('now', 'localtime')
              AND """ + _TS_SQL + """ >= date('now', 'localtime', '-3 days')
            GROUP BY strftime('%Y-%m-%dT00:00:00', ts)
            ON CONFLICT(ts) DO UPDATE SET
                cpu_avg  = excluded.cpu_avg,  cpu_max  = excluded.cpu_max,
                ram_avg  = excluded.ram_avg,  ram_max  = excluded.ram_max,
                disk_avg = excluded.disk_avg, disk_max = excluded.disk_max,
                swap_avg = excluded.swap_avg,
                la1_avg  = excluded.la1_avg,  la1_max  = excluded.la1_max
        """)

        # [R3] Purge par niveau, par le TEMPS et sur la date normalisée
        for _table, _jours in (("metrics_realtime", RETENTION_RAW_DAYS),
                               ("metrics_hourly", RETENTION_HOURLY_DAYS),
                               ("metrics_daily", RETENTION_DAILY_DAYS),
                               ("health_scores", RETENTION_HEALTH_DAYS),
                               ("log_errors", RETENTION_LOG_ERRORS_DAYS),
                               ("changelog", RETENTION_CHANGELOG_DAYS),
                               ("correlations", RETENTION_CHANGELOG_DAYS)):
            try:
                conn.execute("DELETE FROM %s WHERE %s < datetime('now', 'localtime', '-%d days')"
                             % (_table, _TS_SQL, _jours))
            except sqlite3.OperationalError as _e:
                print(f"[RETENTION] {_table} : {_e}", file=sys.stderr)
        conn.commit()
        # WAL checkpoint pour libérer l'espace disque
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        print(f"[RETENTION] ✅ Vacuum terminé ({now_iso})")
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        print(f"[RETENTION] Erreur: {e}", file=sys.stderr)
    finally:
        conn.close()


# ============================================================
# DÉTECTION DE DRIFT CONFIG — Evo 4
# ============================================================
CONFIG_WATCH_PATHS = [
    "/etc/nginx/nginx.conf",
    "/etc/nginx/sites-enabled",
    "/etc/nginx/conf.d",
    "/etc/ssh/sshd_config",
    "/etc/fail2ban/jail.local",
    "/etc/fail2ban/jail.conf",
    "/etc/mysql/my.cnf",
    "/etc/mysql/mysql.conf.d/mysqld.cnf",
    "/etc/php",                        # tout le dossier php (ini, fpm)
    "/etc/postfix/main.cf",
    "/etc/dovecot/dovecot.conf",
    "/etc/hosts",
    "/etc/resolv.conf",
    "/etc/crontab",
    "/etc/sudoers",
    "/etc/passwd",
    "/etc/group",
    "/etc/fstab",
    "/etc/sysctl.conf",
    "/etc/sysctl.d",
    "/usr/local/fastpanel2/app/config",  # config FP2
]


def _hash_path(path: str) -> tuple:
    """Retourne (sha256_hex, size_bytes, mtime) d'un fichier ou dossier.
    Pour un dossier : hash récursif (nom_relatif + contenu de chaque fichier trié).
    Complexité : O(n) avec n = nombre d'octets — inévitable pour un hash correct.
    """
    import hashlib as _hashlib
    p = Path(path)
    if not p.exists():
        return None, 0, 0.0
    try:
        if p.is_file():
            data   = p.read_bytes()
            return _hashlib.sha256(data).hexdigest(), len(data), p.stat().st_mtime
        if p.is_dir():
            h      = _hashlib.sha256()
            total  = 0
            # Tri déterministe pour que le hash soit stable entre deux exécutions
            for child in sorted(p.rglob("*")):
                if not child.is_file():
                    continue
                h.update(str(child.relative_to(p)).encode())
                try:
                    data = child.read_bytes()
                    h.update(data)
                    total += len(data)
                except Exception:
                    pass
            return h.hexdigest(), total, p.stat().st_mtime
    except Exception:
        pass
    return None, 0, 0.0


# CE QUI A CHANGÉ, ET NON « MODIFIÉ (a1b2…) » (08-10). Le journal du collecteur disait « /etc/passwd modifié »
# plusieurs fois par heure, sans un mot de plus. On garde le texte des petits fichiers : pour ceux qui ne
# portent jamais de secret, le changement se dit en clair (compte ajouté, shell changé, ligne sudo) ; pour
# les autres (dovecot, mysql… qui peuvent porter un mot de passe), seulement le NOM des directives touchées.
# Un dossier se résume par fichier : ajouté, retiré, modifié.
_DERIVE_EN_CLAIR = ("/etc/passwd", "/etc/group", "/etc/sudoers", "/etc/hosts", "/etc/resolv.conf", "/etc/fstab",
                    "/etc/crontab", "/etc/sysctl.conf", "/etc/ssh/sshd_config", "/etc/nginx/nginx.conf")
_DERIVE_TEXTE_MAX = 256 * 1024


_DERIVE_SECRET_RE = re.compile(r"(?im)^(\s*[\w.\-]*(?:pass(?:word|wd)?|secret|token|api[_-]?key|private[_-]?key)[\w.\-]*\s*[=:]\s*)(\S.*)$")


def _derive_masque(texte: str) -> str:
    """Le texte d'un fichier de configuration SANS ses secrets : la valeur d'une ligne « password = … » devient « *** » suivi de six
    caractères de son empreinte, de sorte qu'un changement de mot de passe reste visible sans que le mot de passe soit gardé dans la base."""
    return _DERIVE_SECRET_RE.sub(lambda m: m.group(1) + "***" + hashlib.sha256(m.group(2).strip().encode()).hexdigest()[:6], texte)


def _derive_etat(path: str):
    """Le contenu gardé pour comparer : le texte d'un petit fichier, ou {fichier: sha} d'un dossier."""
    p = Path(path)
    try:
        if p.is_file():
            if p.stat().st_size > _DERIVE_TEXTE_MAX:
                return None
            return _derive_masque(p.read_text(errors="replace"))
        if p.is_dir():
            carte = {}
            for f in sorted(p.rglob("*")):
                if f.is_file():
                    try:
                        carte[str(f.relative_to(p))] = hashlib.sha256(f.read_bytes()).hexdigest()[:16]
                    except Exception:
                        pass
            return json.dumps(carte, sort_keys=True)
    except Exception:
        return None
    return None


def _derive_resume(path: str, ancien, nouveau) -> str:
    """Une phrase sur ce qui a changé, jamais un secret."""
    if ancien is None or nouveau is None:
        return "modifié (contenu précédent inconnu : le détail viendra au prochain changement)"
    if Path(path).is_dir():
        try:
            a, b = json.loads(ancien), json.loads(nouveau)
        except Exception:
            return "modifié"
        aj = sorted(set(b) - set(a)); re_ = sorted(set(a) - set(b)); mo = sorted(k for k in set(a) & set(b) if a[k] != b[k])
        morceaux = []
        for lib, l in (("ajouté", aj), ("retiré", re_), ("modifié", mo)):
            if l:
                morceaux.append("%s : %s%s" % (lib, ", ".join(l[:5]), " (+%d)" % (len(l) - 5) if len(l) > 5 else ""))
        return " · ".join(morceaux) or "modifié (métadonnées seules)"
    la = [l for l in ancien.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    lb = [l for l in nouveau.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    if la == lb:
        return "réécrit à l'identique (commentaires ou espaces seulement)"
    if path in ("/etc/passwd", "/etc/group"):
        def carte(lignes):
            return {l.split(":", 1)[0]: l for l in lignes if ":" in l}
        a, b = carte(la), carte(lb)
        morceaux = []
        for nom in sorted(set(b) - set(a)):
            morceaux.append("%s ajouté" % (("compte " if path == "/etc/passwd" else "groupe ") + nom))
        for nom in sorted(set(a) - set(b)):
            morceaux.append("%s retiré" % (("compte " if path == "/etc/passwd" else "groupe ") + nom))
        for nom in sorted(k for k in set(a) & set(b) if a[k] != b[k]):
            pa, pb = a[nom].split(":"), b[nom].split(":")
            if path == "/etc/passwd" and len(pa) >= 7 and len(pb) >= 7:
                ch = []
                if pa[6] != pb[6]:
                    ch.append("shell %s → %s" % (pa[6], pb[6]))
                if pa[5] != pb[5]:
                    ch.append("dossier %s → %s" % (pa[5], pb[5]))
                if pa[2:4] != pb[2:4]:
                    ch.append("uid/gid %s → %s" % (":".join(pa[2:4]), ":".join(pb[2:4])))
                morceaux.append("compte %s : %s" % (nom, ", ".join(ch) or "champ texte modifié"))
            elif path == "/etc/group" and len(pa) >= 4 and len(pb) >= 4:
                ma, mb = set(filter(None, pa[3].split(","))), set(filter(None, pb[3].split(",")))
                d = ["+" + x for x in sorted(mb - ma)] + ["-" + x for x in sorted(ma - mb)]
                morceaux.append("groupe %s : %s" % (nom, " ".join(d) or "modifié"))
        return " · ".join(morceaux[:8]) + (" (+%d)" % (len(morceaux) - 8) if len(morceaux) > 8 else "") or "modifié"
    import difflib
    ajout = [l.strip() for l in lb if l not in la]
    retrait = [l.strip() for l in la if l not in lb]
    if path in _DERIVE_EN_CLAIR:
        d = ["+ " + l[:100] for l in ajout[:4]] + ["- " + l[:100] for l in retrait[:4]]
        reste = len(ajout) + len(retrait) - len(d)
        return " | ".join(d) + (" (+%d lignes)" % reste if reste > 0 else "")
    def directive(l):
        return re.split(r"[\s=:{]", l, 1)[0][:40]
    noms = sorted({directive(l) for l in ajout + retrait if directive(l)})
    return "%d ligne(s) ajoutée(s), %d retirée(s) ; directives touchées : %s" % (len(ajout), len(retrait), ", ".join(noms[:8]) or "?")


def collect_config_snapshots() -> list:
    """[EVO4] Snapshot SHA-256 des fichiers de config critiques.
    Détecte et logue tout changement dans la table changelog.
    Goulot : lecture I/O de N fichiers → parallélisable mais séquentiel suffit
    car les fichiers de config sont petits et l'appel est espacé (5 min).
    """
    now      = datetime.now().isoformat()
    snapshots = []

    conn = get_conn()
    try:
        # Charger les hashes précédents en O(1) via dict
        existing: dict = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT path, sha256 FROM config_snapshots"
            ).fetchall()
        }

        changelog_rows = []
        for path in CONFIG_WATCH_PATHS:
            sha256, size, mtime = _hash_path(path)
            if sha256 is None:
                continue  # fichier/dossier absent

            snapshots.append({
                "path": path, "sha256": sha256, "size": size,
                "mtime": mtime, "last_check": now,
            })

            prev = existing.get(path)
            etat = _derive_etat(path)
            if prev is None:
                # Première observation — on ne logue pas (baseline initiale)
                pass
            elif prev != sha256:
                ancien = conn.execute("SELECT texte FROM config_contenu WHERE path=?", (path,)).fetchone()
                resume = _derive_resume(path, ancien[0] if ancien else None, etat)
                if not resume.startswith("réécrit à l'identique"):
                    sens = path in ("/etc/passwd", "/etc/group", "/etc/sudoers", "/etc/ssh/sshd_config")
                    changelog_rows.append((now, "config_file", path, "modified", prev[:16] + "…", resume[:500],
                                           "warning" if sens else "info"))
                    print(f"[DRIFT] {path} : {resume[:200]}", file=sys.stderr)
            if etat is not None:
                conn.execute("INSERT INTO config_contenu (path, texte) VALUES (?,?) ON CONFLICT(path) DO UPDATE SET texte=excluded.texte",
                             (path, etat))

        # Persistance atomique — la transaction est déjà ouverte par les écritures de config_contenu
        # (sqlite3 l'ouvre seul au premier INSERT) : un BEGIN ici échouait et perdait toute la passe (08-10).
        conn.executemany(
            "INSERT INTO config_snapshots (path, sha256, size, mtime, last_check) "
            "VALUES (?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
            "sha256=excluded.sha256, size=excluded.size, "
            "mtime=excluded.mtime, last_check=excluded.last_check",
            [(s["path"], s["sha256"], s["size"], s["mtime"], s["last_check"])
             for s in snapshots],
        )
        if changelog_rows:
            conn.executemany(
                "INSERT INTO changelog "
                "(ts,entity_type,entity_name,change_type,old_value,new_value,severity) "
                "VALUES (?,?,?,?,?,?,?)",
                changelog_rows,
            )
        conn.commit()
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        print(f"[DRIFT] Erreur snapshot: {e}", file=sys.stderr)
    finally:
        conn.close()

    return snapshots


# PERF[O4]: collect_sysctl_security() — 10 appels sysctl séquentiels → 1 seul appel batch.
# Avant : 10 × subprocess.run("sysctl -n param") = 10 fork+exec+wait.
# Après : 1 × subprocess.run(["sysctl", "-n", p1, p2, ...]) = 1 fork+exec+wait.
# Gain  : ~10× sur cette fonction (typiquement 1-2s → 0.1-0.2s).
def collect_sysctl_security():
    results = []
    now = datetime.now().isoformat()
    params = list(SECURITY_SYSCTL.keys())

    # Un seul appel sysctl avec tous les paramètres
    out = run_cmd(["sysctl", "-n"] + params, timeout=5)
    values = out.splitlines() if out else []

    # Vérification : on doit avoir autant de valeurs que de paramètres
    # Si sysctl échoue sur certains params, on tombe dans le fallback ligne par ligne.
    if len(values) != len(params):
        # Fallback individuel en cas de désaccord (rare — kernel trop vieux)
        values = []
        for param in params:
            v = run_cmd(["sysctl", "-n", param], timeout=3).strip() or "unknown"
            values.append(v)

    for param, value in zip(params, values):
        info = SECURITY_SYSCTL[param]
        value = value.strip() or "unknown"
        if value == "unknown":
            status = "warning"
        elif info["recommended"] and value not in info.get("accepted", [info["recommended"]]):
            status = "critical" if info.get("critical") and value == info["critical"] else "warning"
        else:
            status = "ok"
        results.append({
            "param": param, "value": value,
            "recommended": info["recommended"], "status": status,
            "description": info["description"], "last_check": now,
        })
    return results


def collect_disk_smart():
    """SMART RÉEL (08-10) : le relevé ne lisait que « PASSED/FAILED » et posait 0 partout — or ce qui annonce la mort
    d'un disque, des semaines avant, c'est l'usure, les secteurs réalloués ou en attente, les erreurs. smartctl -j
    (JSON) lit ATA, SSD et NVMe de la même façon. La forme est un POINT D'ÉVOLUTION (points/EC_sys_formes.py)."""
    smart_data = []
    now = datetime.now().isoformat()
    if not _qui("smartctl"):
        return []
    lsblk_out = run_cmd("lsblk -d -n -o NAME,TYPE")
    for line in lsblk_out.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[1] != "disk":
            continue
        dev = f"/dev/{parts[0]}"
        try:
            d = run_json(["smartctl", "-j", "-a", dev], {}, timeout=30)
        except Exception:
            d = {}
        smart_data.append(_sys_formes("disque_smart", d=d, dev=dev, now=now))
    return smart_data


def collect_phpfpm_pools():
    """Les pools PHP-FPM RÉELS (08-10) : processus vivants par pool, plafond pm.max_children, et la saturation
    (« reached pm.max_children » dans le journal du jour). Le relevé posait 0 partout. Les LECTURES restent ici ;
    la forme est un POINT D'ÉVOLUTION (points/EC_sys_formes.py)."""
    now = datetime.now().isoformat()
    confs = list(Path("/etc/php").glob("*/fpm/pool.d/*.conf")) + list(Path("/opt").glob("php*/etc/php-fpm.d/*.conf")) + \
        list(Path("/etc").glob("php-fpm.d/*.conf")) + list(Path("/etc/opt").glob("remi/php*/php-fpm.d/*.conf"))
    lus = []
    for pool_conf in confs:
        try:
            lus.append([str(pool_conf), pool_conf.read_text(errors="replace")])
        except Exception:
            continue
    ps = run_cmd(["ps", "-eo", "stat=,args="], timeout=10) or ""
    jour = datetime.now().strftime("%d-%b-%Y")
    journaux = []
    for f in list(Path("/var/log").glob("php*fpm*.log")) + list(Path("/var/log").glob("php-fpm/*.log")):
        try:
            journaux.append(f.read_text(errors="replace"))
        except Exception:
            pass
    return _sys_formes("pools_php", confs=lus, ps=ps, journaux=journaux, jour=jour, now=now)


def collect_redis_stats():
    out = run_cmd("redis-cli INFO stats")
    if out:
        hits   = re.search(r'keyspace_hits:(\d+)', out)
        misses = re.search(r'keyspace_misses:(\d+)', out)
        if hits and misses:
            total = int(hits.group(1)) + int(misses.group(1))
            hit_rate = round(100.0 * int(hits.group(1)) / total, 1) if total > 0 else 0
            return {"ts": datetime.now().isoformat(), "hit_rate": hit_rate,
                    "total_keys": 0, "last_check": datetime.now().isoformat()}
    return None


def collect_dns_servers():
    servers = []
    now = datetime.now().isoformat()
    if Path("/etc/bind/named.conf").exists():
        out = run_cmd("named -v")
        version = re.search(r'BIND ([\d.]+)', out)
        servers.append({"server_type": "bind",
                        "version": version.group(1) if version else "unknown",
                        "running": 1 if run_cmd("systemctl is-active bind9").strip() == "active" else 0,
                        "last_check": now})
    if Path("/etc/powerdns/pdns.conf").exists():
        servers.append({"server_type": "powerdns", "version": "unknown",
                        "running": 1 if run_cmd("systemctl is-active pdns").strip() == "active" else 0,
                        "last_check": now})
    return servers, []


def collect_backup_runs():
    runs = []
    now = datetime.now().isoformat()
    conf_candidates = [
        Path("/root/.config/rclone/rclone.conf"),
        Path("/etc/rclone/rclone.conf"),
        Path("/home/rclone/.config/rclone/rclone.conf"),
    ]
    for conf in conf_candidates:
        if not conf.exists():
            continue
        try:
            config = configparser.ConfigParser()
            config.read(conf)
            for section in config.sections():
                log_status = "unknown"
                log_path = Path(f"/var/log/rclone/{section}.log")
                if log_path.exists():
                    last_line = run_cmd(f"tail -1 {shlex.quote(str(log_path))}")
                    if "Transferred" in last_line:
                        log_status = "success"
                    elif "ERROR" in last_line:
                        log_status = "error"
                runs.append({"remote": section, "ts": now, "status": log_status,
                             "size_gb": 0, "files_count": 0, "last_check": now})
        except Exception:
            pass
    return runs


def collect_vpn_connections():
    vpns = []
    now = datetime.now().isoformat()
    # « wg show » introuvable ou refusé écrit une ERREUR : fusionnée à la sortie (shell), elle se lisait comme un tunnel actif.
    rc, out, _err = run_cmd_ex(["wg", "show"], 5) if _qui("wg") else (None, "", "")
    if rc == 0 and out.strip():
        vpns.append({"type": "wireguard", "name": "wg0", "status": "active", "last_check": now})
    data = run_json(["tailscale", "status", "--json"], {}, timeout=10) if _qui("tailscale") else {}
    if data:
        self_data = data.get("Self") or {}
        vpns.append({"type": "tailscale",
                     "name": (self_data.get("DNSName") or "").split(".")[0],
                     "status": "connected", "last_check": now})
    return vpns


def collect_cron_jobs():
    jobs = []
    now  = datetime.now().isoformat()

    def parse_cron_lines(text, user="root"):
        # La forme d'une ligne de crontab est un POINT D'ÉVOLUTION (points/EC_sys_formes.py) ; les lectures restent ici.
        jobs.extend(_sys_formes("cron_lignes", texte=text, utilisateur=user, now=now))

    out = run_cmd("crontab -l 2>/dev/null")
    if out and "no crontab" not in out.lower():
        parse_cron_lines(out, "root")

    if Path("/etc/crontab").exists():
        try:
            parse_cron_lines(Path("/etc/crontab").read_text(errors="replace"), "system")
        except Exception:
            pass

    cron_d = Path("/etc/cron.d")
    if cron_d.exists():
        for f in cron_d.iterdir():
            if f.is_file() and not f.name.startswith("."):
                try:
                    parse_cron_lines(f.read_text(errors="replace"), f.name)
                except Exception:
                    pass

    spool = Path("/var/spool/cron/crontabs")
    if spool.exists():
        for f in spool.iterdir():
            if f.is_file():
                try:
                    parse_cron_lines(f.read_text(errors="replace"), f.name)
                except Exception:
                    pass

    return jobs


# Une ligne d'authorized_keys : [options] type données [commentaire]. Le type est le premier mot qui en est un.
_CLE_SSH_RE = re.compile(r"(?:^|\s)((?:sk-)?(?:ssh-(?:rsa|dss|ed25519)|ecdsa-sha2-nistp\d+)(?:@openssh\.com)?)\s+([A-Za-z0-9+/=]+)(?:\s+(.*))?$")


def collect_ssh_authorized_keys():
    keys = []
    now  = datetime.now().isoformat()
    seen = set()

    home_users = []
    try:
        for line in Path("/etc/passwd").read_text().splitlines():
            parts = line.split(":")
            if len(parts) >= 6:
                user, uid, home = parts[0], int(parts[2]), parts[5]
                if uid == 0 or uid >= 1000:
                    home_users.append((user, Path(home)))
    except Exception:
        home_users = [("root", Path("/root"))]

    for user, home in home_users:
        auth_file = home / ".ssh" / "authorized_keys"
        if not auth_file.exists():
            continue
        try:
            for line in auth_file.read_text(errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                # Une clé peut être précédée d'options (command="…", no-pty, from=…) : prendre le premier mot pour le type et le deuxième
                # pour les données donnait, à toute clé à options, pour « données » le nom de son type : toutes les clés à options d'un
                # compte portaient la MÊME empreinte, et seule la première était vue (ni retirée, ni nouvelle pour les autres).
                m = _CLE_SSH_RE.search(line)
                if not m:
                    continue
                key_type, key_data = m.group(1), m.group(2)
                comment  = ((m.group(3) or "").split() or [""])[0]
                key_hash = hashlib.md5(key_data.encode()).hexdigest()[:16]
                uid_key  = f"{user}:{key_hash}"
                if uid_key not in seen:
                    seen.add(uid_key)
                    keys.append({"user": user, "key_type": key_type,
                                 "key_hash": key_hash, "comment": comment,
                                 "last_check": now})
        except Exception:
            pass

    return keys


def collect_firewall_rules():
    """Les RÈGLES, pas les en-têtes de chaîne (08-10 : « Chain INPUT (policy ACCEPT) » comptait comme une règle) ;
    iptables (forme -S) et nftables (Orion filtre en nft : le relevé ne voyait rien de ses 84 règles)."""
    rules = []
    now = datetime.now().isoformat()
    # LES POLITIQUES ET LES CHAÎNES AUSSI (09-10) : sans « -P INPUT ACCEPT », aucun verdict n'était possible.
    for outil in ("iptables", "ip6tables"):
        for l in (run_cmd([outil, "-S"], timeout=10) or "").splitlines() if _qui(outil) else []:
            if l.startswith(("-A ", "-P ", "-N ")):
                act = ("POLICY:" + l.split()[-1]) if l.startswith("-P ") else ("CHAIN" if l.startswith("-N ") else
                      ("DENY" if re.search(r"-j (DROP|REJECT)", l) else ("ALLOW" if "-j ACCEPT" in l else "AUTRE")))
                m = re.search(r"--dports? (\d+)", l)
                rules.append({"tool": outil, "chain": l.split()[1], "action": act, "port": m.group(1) if m else "",
                              "raw": l[:200], "last_check": now})
    # nft ne se lit QUE s'il porte autre chose qu'iptables : sur iptables-nft, ce sont les mêmes règles,
    # comptées deux fois (51 + 67 sur Orion le 09-10).
    if _qui("nft") and not any(r["tool"] == "iptables" for r in rules):
        chaine = ""
        for l in (run_cmd(["nft", "list", "ruleset"], timeout=10) or "").splitlines():
            t = l.strip()
            if t.startswith("chain "):
                chaine = t.split()[1]
            elif t and not t.startswith(("table ", "chain ", "type ", "policy ", "}", "#", "set ", "elements", "flags ", "counter packets")) \
                    and re.search(r"\b(accept|drop|reject|jump|goto|return|dnat|snat|masquerade)\b", t):
                act = "DENY" if re.search(r"\b(drop|reject)\b", t) else ("ALLOW" if " accept" in " " + t else "AUTRE")
                m = re.search(r"dport (\d+)", t)
                rules.append({"tool": "nftables", "chain": chaine, "action": act, "port": m.group(1) if m else "",
                              "raw": t[:200], "last_check": now})
    return rules


# ============================================================
# LE SENSORIUM ÉLARGI (08-10) — ce que la mémoire notait faute de capteur
# ============================================================
# « config.json est vide », « omniroute n'est pas installé », « faststat.service existe » : ces
# souvenirs sont nés parce qu'aucun capteur ne relevait ces états, et ils sont restés faux des jours
# après la réparation. Un état se MESURE : services, config de Cassandra, logiciels, mises à jour.

def _sysv_au_demarrage(nom: str) -> bool:
    """Un service à l'ancienne (script /etc/init.d, que systemd enveloppe dans une unité « generated ») se lance avec la machine quand un lien de démarrage existe pour lui."""
    import glob as _glob
    return bool(re.fullmatch(r"[A-Za-z0-9_.+-]{1,64}", nom or "")) and bool(_glob.glob("/etc/rc[2345].d/S[0-9][0-9]" + nom))


_SERVICES_CPU = {}               # unité → (nanosecondes de processeur, instant) de la passe d'avant : le processeur se lit entre deux passes


def collect_system_services() -> list:
    """Tous les services systemd chargés, en UN appel : état, sous-état, activation au démarrage, type.
    La table system_services existait sans écrivain : le modèle du monde ne connaissait aucun service."""
    now = datetime.now().isoformat()
    if not _qui("systemctl"):
        return collect_services_sans_systemd()
    out = run_cmd(["systemctl", "show", "*.service", "--no-pager", "-p", _releves.PROPRIETES_SERVICE], timeout=20)
    services, cur, instant = [], {}, time.monotonic()

    def _pousser(u):
        nom = (u.get("Id") or "").strip()
        if not nom.endswith(".service") or u.get("LoadState") != "loaded":
            return
        m = _releves.mesures_service(u, _SERVICES_CPU.get(nom), instant)
        _SERVICES_CPU[nom] = (m.pop("cpu_ns"), instant)
        services.append(dict({"name": nom[:-8], "status": u.get("ActiveState") or "?",
                              "sub_state": u.get("SubState") or "", "unit_file_state": u.get("UnitFileState") or "",
                              "unit_type": u.get("Type") or "", "description": (u.get("Description") or "")[:120],
                              "enabled": 1 if u.get("UnitFileState") in ("enabled", "enabled-runtime") or (u.get("UnitFileState") == "generated" and _sysv_au_demarrage(nom[:-8])) else 0,
                              "active": 1 if u.get("ActiveState") == "active" else 0, "last_check": now}, **m))

    for ligne in (out or "").splitlines():
        if not ligne.strip():
            _pousser(cur)
            cur = {}
            continue
        if "=" in ligne:
            k, v = ligne.split("=", 1)
            cur[k.strip()] = v.strip()
    _pousser(cur)
    return sorted(services, key=lambda s: s["name"])


# Les clés dont on peut dire la VALEUR : adresses, modèles, fournisseurs, interrupteurs. Tout ce qui ressemble
# à un secret n'est jamais lu au-delà de « posé / vide ».
_CONFIG_SECRET_RE = re.compile(r"(?i)(key|token|secret|pass|pwd|cred|auth|cookie|session|salt|cle|mdp)")
_CONFIG_SURE_RE = re.compile(r"(?i)(_url$|^url$|model$|provider$|_enabled$|^enabled$|_paused$|_hour$|_day$|^lang)")
CASSANDRA_CONFIG = os.environ.get("SENSORIUM_CONFIG_JSON") or "/etc/cassandra/config.json"


def _config_valeur_sure(cle: str, v) -> str:
    if isinstance(v, bool):
        return "oui" if v else "non"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if re.match(r"(?i)^[a-z][a-z0-9+.-]*://", s):
        s = re.sub(r"(?i)^([a-z][a-z0-9+.-]*://)[^/@]*@", r"\1", s)    # jamais d'identifiants d'URL
        s = s.split("?", 1)[0]
    return s[:120]


def collect_cassandra_config() -> list:
    """La config de Cassandra, clé par clé : posée ou vide, et la valeur des seules clés sans secret.
    Le fichier lui-même est un relevé : absent, vide (0 octet) ou illisible se dit tel quel."""
    now = datetime.now().isoformat()
    lignes = []
    try:
        st = os.stat(CASSANDRA_CONFIG)
    except OSError:
        if _noyau_v19_present():
            return []            # la V19 garde ses réglages module par module, dans ses bases : pas de config.json à attendre
        return [{"cle": "__fichier__", "etat": "absent", "valeur": "", "last_check": now}]
    if st.st_size == 0:
        return [{"cle": "__fichier__", "etat": "vide", "valeur": "0 octet", "last_check": now}]
    try:
        with open(CASSANDRA_CONFIG, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError("pas un objet JSON")
    except Exception as e:
        return [{"cle": "__fichier__", "etat": "illisible", "valeur": str(e)[:120], "last_check": now}]
    lignes.append({"cle": "__fichier__", "etat": "ok", "valeur": "%d clés, %d octets" % (len(d), st.st_size), "last_check": now})
    for cle in sorted(d):
        v = d[cle]
        vide = v is None or v == "" or v == [] or v == {}
        sure = bool(_CONFIG_SURE_RE.search(cle)) and not _CONFIG_SECRET_RE.search(cle) and not isinstance(v, (dict, list))
        lignes.append({"cle": str(cle)[:80], "etat": "vide" if vide else "posé",
                       "valeur": "" if (vide or not sure) else _config_valeur_sure(cle, v), "last_check": now})
    return lignes


# Les logiciels dont l'absence ou la présence change une réponse. On relève aussi l'ABSENCE : « omniroute
# n'est pas installé » doit pouvoir se lire, pas se supposer.
LOGICIELS_SUIVIS = ("nginx", "apache2", "docker", "tailscale", "ollama", "omniroute", "fail2ban-client", "mysql",
                    "mariadb", "psql", "redis-server", "php", "certbot", "rclone", "node", "npm", "python3", "git",
                    "ufw", "nft", "iptables", "smartctl", "postfix", "dovecot", "proftpd", "mogwai", "caddy",
                    "claude", "sqlite3", "curl", "wg", "exim4")


def collect_installed_software() -> list:
    import shutil as _sh
    now = datetime.now().isoformat()
    chemin = os.environ.get("PATH", "") + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
    out = []
    for nom in LOGICIELS_SUIVIS:
        p = _sh.which(nom, path=chemin)
        version = ""
        if p and nom not in _SANS_VERSION:
            _rc, sortie, erreurs = run_cmd_ex([p] + _ARG_VERSION.get(nom, ["--version"]), timeout=6)
            version = _releves.version(sortie or erreurs)
        out.append({"nom": nom, "installe": 1 if p else 0, "chemin": p or "", "version": version, "last_check": now})
    return out


# Comment chaque logiciel dit sa version (« --version » par défaut) ; ceux que l'on n'interroge pas : leurs propres programmes de la maison, ou sans réponse simple.
_ARG_VERSION = {"nginx": ["-v"], "apache2": ["-v"], "php": ["-v"], "tailscale": ["version"], "rclone": ["version"], "caddy": ["version"], "ufw": ["version"],
                "proftpd": ["-v"], "wg": ["--version"], "exim4": ["--version"]}
_SANS_VERSION = {"claude", "mogwai", "omniroute", "postfix"}


def _qui(nom: str) -> str:
    import shutil as _sh
    return _sh.which(nom, path=os.environ.get("PATH", "") + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin") or ""


def collect_apt_updates() -> list:
    """Mises à jour en attente, QUEL QUE SOIT le gestionnaire (08-10 : Cassandra n'est pas faite pour la seule
    Debian d'Orion). Lecture seule partout : simulation apt, `check-update` dnf/yum, `checkupdates` pacman (base
    temporaire, jamais la vraie), `zypper list-updates`, `apk version`. Une passe par heure suffit."""
    now = datetime.now().isoformat()
    total, secu, noms, gest = None, 0, [], ""
    if _qui("apt-get"):
        gest = "apt"
        sortie = run_cmd(["apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade"], timeout=120)
        inst = [l for l in (sortie or "").splitlines() if l.startswith("Inst ")]
        s_l = [l for l in inst if "-security" in l or "Debian-Security" in l]
        total, secu, noms = len(inst), len(s_l), [l.split()[1] for l in s_l[:12]]
    elif _qui("dnf") or _qui("yum"):
        gest = "dnf" if _qui("dnf") else "yum"
        sortie = run_cmd([gest, "-q", "check-update"], timeout=180)
        lignes = [l for l in (sortie or "").splitlines() if l and not l.startswith((" ", "Last", "Obsoleting")) and len(l.split()) == 3]
        total = len(lignes)
        sec = run_cmd([gest, "-q", "updateinfo", "list", "--security"], timeout=180)
        s_l = [l for l in (sec or "").splitlines() if l.strip() and len(l.split()) >= 3]
        secu, noms = len(s_l), [l.split()[-1] for l in s_l[:12]]
    elif _qui("checkupdates"):
        gest = "pacman"
        sortie = run_cmd(["checkupdates"], timeout=180)
        total = len([l for l in (sortie or "").splitlines() if "->" in l])
    elif _qui("zypper"):
        gest = "zypper"
        sortie = run_cmd(["zypper", "-q", "--non-interactive", "list-updates"], timeout=180)
        total = len([l for l in (sortie or "").splitlines() if l.startswith("v ")])
        sec = run_cmd(["zypper", "-q", "--non-interactive", "list-patches", "--category", "security"], timeout=180)
        secu = len([l for l in (sec or "").splitlines() if "| security" in l])
    elif _qui("apk"):
        gest = "apk"
        sortie = run_cmd(["apk", "version", "-l", "<"], timeout=120)
        total = len([l for l in (sortie or "").splitlines() if "<" in l])
    if total is None:
        return []
    return [{"total": total, "securite": secu, "paquets": ", ".join(noms), "gestionnaire": gest, "last_check": now}]


def collect_mounts() -> list:
    """TOUS les systèmes de fichiers réels (08-10) : le relevé ne regardait que « / ». Une machine qui sert
    /var ou /home sur un autre disque, un NAS monté, un volume de sauvegarde — leur remplissage, et celui des
    inodes (un disque à 40 % peut être plein d'inodes)."""
    now = datetime.now().isoformat()
    types_exclus = ("tmpfs", "devtmpfs", "overlay", "squashfs", "proc", "sysfs", "cgroup", "cgroup2", "efivarfs",
                    "ramfs", "autofs", "fuse.lxcfs", "nsfs", "tracefs", "debugfs")
    cmd = ["df", "-P", "-T", "-k"]
    for t in types_exclus:
        cmd += ["-x", t]
    out = run_cmd(cmd, timeout=15)
    inodes = {}
    out_i = run_cmd(["df", "-P", "-i"] + [a for t in types_exclus for a in ("-x", t)], timeout=15)
    for l in (out_i or "").splitlines()[1:]:
        p = l.split()
        if len(p) >= 6 and p[4].endswith("%"):
            try:
                inodes[p[5]] = float(p[4].rstrip("%"))
            except ValueError:
                pass
    montages, vus = [], set()
    for l in (out or "").splitlines()[1:]:
        p = l.split()
        if len(p) < 7 or not p[5].endswith("%"):
            continue
        dev, fstype, mp = p[0], p[1], " ".join(p[6:])
        if mp in vus or mp.startswith(("/snap/", "/var/lib/docker/", "/run/")):
            continue
        vus.add(mp)
        try:
            total_gb, used_gb = int(p[2]) / 1024 ** 2, int(p[3]) / 1024 ** 2
            pct = float(p[5].rstrip("%"))
        except ValueError:
            continue
        montages.append({"device": dev, "mountpoint": mp, "fstype": fstype, "total_gb": round(total_gb, 1),
                         "used_gb": round(used_gb, 1), "percent": pct, "inode_pct": inodes.get(mp), "last_check": now})
    return montages


def collect_storage_health() -> list:
    """RAID logiciel (mdadm) et pools ZFS : un miroir dégradé ne se voit pas dans le remplissage du disque."""
    now = datetime.now().isoformat()
    out = []
    try:
        md = Path("/proc/mdstat").read_text(errors="replace")
        nom = None
        for l in md.splitlines():
            m = re.match(r"^(md\d+)\s*:\s*(\w+)\s+(\w+)", l)
            if m:
                nom = m.group(1)
                out.append({"nom": nom, "type": m.group(3), "etat": m.group(2), "detail": "", "last_check": now})
            elif nom and re.search(r"\[[U_]+\]", l):
                motif = re.search(r"\[([U_]+)\]", l).group(1)
                out[-1]["detail"] = motif
                if "_" in motif:
                    out[-1]["etat"] = "dégradé"
            if re.search(r"(recovery|resync)\s*=", l) and out:
                out[-1]["detail"] += " · reconstruction en cours"
    except Exception:
        pass
    if _qui("zpool"):
        for l in (run_cmd(["zpool", "list", "-H", "-o", "name,health,capacity"], timeout=15) or "").splitlines():
            p = l.split("\t")
            if len(p) >= 3:
                out.append({"nom": p[0], "type": "zfs", "etat": p[1].lower(), "detail": "rempli à %s" % p[2], "last_check": now})
    return out


def collect_interfaces() -> list:
    """Les interfaces réseau, leur état et leurs adresses, et laquelle porte la route par défaut."""
    now = datetime.now().isoformat()
    out = []
    try:
        adr = run_json(["ip", "-j", "addr"], [], timeout=5)
    except Exception:
        adr = []
    defaut = ""
    try:
        rt = run_json(["ip", "-j", "route", "show", "default"], [], timeout=5)
        if rt:
            defaut = rt[0].get("dev") or ""
    except Exception:
        pass
    for itf in adr:
        nom = itf.get("ifname") or ""
        if not nom or nom == "lo" or nom.startswith(("veth", "br-", "docker")):
            continue
        infos = [a for a in (itf.get("addr_info") or []) if a.get("local") and a.get("scope") == "global"]
        v4 = [a["local"] for a in infos if a.get("family") == "inet"]
        v6 = [a["local"] for a in infos if a.get("family") == "inet6"]
        ips = v4[:3] + v6[:1] + (["+%d IPv6" % (len(v6) - 1)] if len(v6) > 1 else [])
        out.append({"nom": nom, "etat": (itf.get("operstate") or "?").lower(), "adresses": ", ".join(ips),
                    "route_defaut": 1 if nom == defaut else 0, "last_check": now})
    return out


def collect_hardware_state() -> list:
    """Températures (zones thermiques et hwmon), batterie (portables), heure synchronisée, OS, virtualisation,
    pare-feu actif, AppArmor / SELinux. Chaque mesure absente reste vide : rien n'est inventé. Les LECTURES restent
    ici ; la forme est un POINT D'ÉVOLUTION (points/EC_sys_formes.py)."""
    now = datetime.now().isoformat()
    e = {"last_check": now}
    temps = []
    for f in list(Path("/sys/class/thermal").glob("thermal_zone*/temp")) + list(Path("/sys/class/hwmon").glob("hwmon*/temp*_input")):
        try:
            temps.append(int(f.read_text().strip()) / 1000.0)
        except Exception:
            pass
    e["temp_max"] = _sys_formes("temperature_max", valeurs=temps)
    bat = sorted(Path("/sys/class/power_supply").glob("BAT*"))
    if bat:
        try:
            e["batterie"] = "%s%% · %s" % ((bat[0] / "capacity").read_text().strip(), (bat[0] / "status").read_text().strip().lower())
        except Exception:
            e["batterie"] = ""
    else:
        e["batterie"] = ""
    td = run_cmd(["timedatectl", "show", "-p", "NTPSynchronized", "-p", "Timezone"], timeout=5) if _qui("timedatectl") else ""
    e.update(_sys_formes("heure_systeme", td=td))
    try:
        texte_os = Path("/etc/os-release").read_text()
    except Exception:
        texte_os = ""
    e["os"] = _sys_formes("nom_du_systeme", texte=texte_os)
    e["arch"] = os.uname().machine
    e["virtualisation"] = (run_cmd(["systemd-detect-virt"], timeout=5) or "").strip() if _qui("systemd-detect-virt") else ""
    # Le pare-feu RÉELLEMENT actif : on demande à chacun, dans l'ordre où ils se superposent.
    fw = ""
    if _qui("ufw"):
        s = run_cmd(["ufw", "status"], timeout=8) or ""
        if "Status: active" in s or "État : actif" in s:
            fw = "ufw actif"
    if not fw and _qui("firewall-cmd"):
        if (run_cmd(["firewall-cmd", "--state"], timeout=8) or "").strip() == "running":
            fw = "firewalld actif"
    if not fw and _qui("nft"):
        n = _sys_formes("regles_nft", texte=run_cmd(["nft", "list", "ruleset"], timeout=8) or "")
        if n:
            fw = "nftables (%d règles)" % n
    if not fw and _qui("iptables"):
        n = _sys_formes("regles_iptables", texte=run_cmd(["iptables", "-S"], timeout=8) or "")
        fw = ("iptables (%d règles)" % n) if n else "aucune règle"
    e["pare_feu"] = fw
    mac = []
    try:
        if Path("/sys/module/apparmor/parameters/enabled").read_text().strip() == "Y":
            mac.append("AppArmor")
    except Exception:
        pass
    if _qui("getenforce"):
        mac.append("SELinux " + (run_cmd(["getenforce"], timeout=5) or "?").strip().lower())
    e["securite_noyau"] = ", ".join(mac)
    return [e]


def collect_hardware_complet() -> list:
    """L'état matériel (collect_hardware_state, dont la forme ne change pas) et ce qui ne change guère : processeur, constructeur, installation,
    passerelle, nom inverse, politique d'entrée du pare-feu, mises à jour automatiques, disques."""
    lignes = collect_hardware_state()
    for e in lignes:
        try:
            e.update(_fiche_materiel())
        except Exception as ex:
            e.update(dict.fromkeys(_FICHE_CLES, ""))
            print("[FICHE] matériel indisponible : %s" % ex, file=sys.stderr)
    return lignes


_FICHE_CLES = ("cpu_modele", "cpu_coeurs", "cpu_fils", "cpu_mhz", "constructeur", "carte", "bios", "installee", "demarree", "passerelle", "inverse",
               "ip_publique", "pare_feu_entree", "maj_auto", "disques")


def _lire(chemin: str) -> str:
    try:
        return Path(chemin).read_text(errors="replace").strip()
    except Exception:
        return ""


def _fiche_materiel() -> dict:
    """Ce qui ne change guère : le processeur, le constructeur (DMI), la date d'installation (les clés d'hôte SSH naissent au premier démarrage),
    le dernier démarrage, la passerelle, le nom inverse de l'adresse publique, la politique d'entrée du pare-feu, les mises à jour automatiques, les disques."""
    cpu = _releves.processeur(_lire("/proc/cpuinfo"))
    dmi = {k: _lire("/sys/class/dmi/id/" + k) for k in ("sys_vendor", "product_name", "board_vendor", "board_name", "bios_vendor", "bios_version", "bios_date")}
    naissances = []
    for f in list(Path("/etc/ssh").glob("ssh_host_*_key.pub")) + [Path("/etc/machine-id")]:
        try:
            naissances.append(f.stat().st_mtime)
        except Exception:
            pass
    demarree = ""
    try:
        demarree = (datetime.now() - timedelta(seconds=float(_lire("/proc/uptime").split()[0]))).isoformat()[:19]
    except Exception:
        pass
    routes = run_json(["ip", "-j", "route", "show", "default"], [], timeout=5) if _qui("ip") else []
    ip_pub, inverse = _ip_publique(), ""
    if ip_pub:
        if _qui("dig"):
            inverse = (run_cmd_ex(["dig", "+short", "+time=3", "+tries=1", "-x", ip_pub], timeout=6)[1] or "").strip().splitlines()[:1]
            inverse = inverse[0].rstrip(".") if inverse else ""
        elif _qui("getent"):
            p = (run_cmd_ex(["getent", "hosts", ip_pub], timeout=6)[1] or "").split()
            inverse = p[1] if len(p) > 1 else ""
    return {"cpu_modele": cpu["modele"], "cpu_coeurs": cpu["coeurs"], "cpu_fils": cpu["fils"], "cpu_mhz": cpu["mhz"],
            "constructeur": " ".join(x for x in (dmi["sys_vendor"], dmi["product_name"]) if x)[:80],
            "carte": " ".join(x for x in (dmi["board_vendor"], dmi["board_name"]) if x)[:80],
            "bios": (" ".join(x for x in (dmi["bios_vendor"], dmi["bios_version"]) if x) + (" (%s)" % dmi["bios_date"] if dmi["bios_date"] else ""))[:80],
            "installee": datetime.fromtimestamp(min(naissances)).strftime("%Y-%m-%d") if naissances else "", "demarree": demarree,
            "passerelle": str((routes[0].get("gateway") if routes and isinstance(routes[0], dict) else "") or ""), "inverse": inverse[:120], "ip_publique": ip_pub,
            "pare_feu_entree": _releves.politique_entree(run_cmd_ex(["iptables", "-S", "INPUT"], timeout=8)[1]) if _qui("iptables") else "",
            "maj_auto": _releves.maj_auto(_lire("/etc/apt/apt.conf.d/20auto-upgrades")),
            "disques": json.dumps(_releves.disques(run_json(["lsblk", "-dJ", "-o", "NAME,MODEL,SIZE,ROTA,TYPE"], {}, timeout=8)) if _qui("lsblk") else [], ensure_ascii=False)}


def collect_services_sans_systemd() -> list:
    """Une machine sans systemd (Alpine, conteneur, vieille Devuan) : `service --status-all` ou `rc-status`."""
    now = datetime.now().isoformat()
    out = []
    if _qui("rc-status"):
        for l in (run_cmd(["rc-status", "-a"], timeout=15) or "").splitlines():
            m = re.match(r"^\s*(\S+)\s+\[\s*(\w+)\s*\]", l)
            if m:
                out.append({"name": m.group(1), "status": "active" if m.group(2) == "started" else m.group(2),
                            "sub_state": m.group(2), "unit_file_state": "", "unit_type": "", "description": "",
                            "enabled": 0, "active": 1 if m.group(2) == "started" else 0, "last_check": now})
    elif _qui("service"):
        for l in (run_cmd(["service", "--status-all"], timeout=20) or "").splitlines():
            m = re.match(r"^\s*\[\s*([+\-?])\s*\]\s+(\S+)", l)
            if m:
                act = {"+": "active", "-": "inactive"}.get(m.group(1), "?")
                out.append({"name": m.group(2), "status": act, "sub_state": "", "unit_file_state": "", "unit_type": "",
                            "description": "", "enabled": 0, "active": 1 if act == "active" else 0, "last_check": now})
    return out


def collect_system_state() -> list:
    """Uptime, redémarrage requis, état de Tailscale sur cette machine : les petits faits qu'on cite souvent."""
    now = datetime.now().isoformat()
    etat = {"last_check": now}
    try:
        with open("/proc/uptime") as f:
            etat["uptime_s"] = int(float(f.read().split()[0]))
    except Exception:
        etat["uptime_s"] = None
    etat["reboot_required"] = 1 if Path("/var/run/reboot-required").exists() else 0
    try:
        etat["reboot_pkgs"] = Path("/var/run/reboot-required.pkgs").read_text(errors="replace").replace("\n", " ").strip()[:200]
    except Exception:
        etat["reboot_pkgs"] = ""
    try:
        d = run_json(["tailscale", "status", "--json"], {}, timeout=8)
        etat["tailscale"] = d.get("BackendState") or ""
        etat["tailscale_ip"] = ((d.get("Self") or {}).get("TailscaleIPs") or [""])[0]
    except Exception:
        etat["tailscale"], etat["tailscale_ip"] = "", ""
    return [etat]


def _sonde_http(domaine: str, ip: str = "") -> str:
    """Le site répond-il, ICI, par le serveur web ? Sur l'adresse où le site ÉCOUTE (FastPanel lie ses sites à
    l'IP du réseau local, pas à 127.0.0.1 : sondés sur 127.0.0.1, tous « ne répondaient pas »), puis par le DNS
    public. HTTPS d'abord (certificat non vérifié : le certificat a son propre relevé), HTTP sinon. Rend le
    code, ou « 000 » si rien ne répond."""
    cibles = []
    for adr in ([ip] if ip else []) + ["127.0.0.1", ""]:
        if adr not in cibles:
            cibles.append(adr)
    for adr in cibles:
        for schema, port in (("https", 443), ("http", 80)):
            cmd = ["curl", "-sk", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "4"]
            if adr:
                cmd += ["--resolve", "%s:%d:%s" % (domaine, port, adr.strip("[]"))]
            code = (run_cmd(cmd + ["%s://%s/" % (schema, domaine)], timeout=6) or "").strip()[-3:]
            if code.isdigit() and code != "000":
                return code
    return "000"


# ============================================================
# SAUVEGARDE DB
# ============================================================
def save_metrics(m):
    conn = get_conn()
    conn.execute("""INSERT INTO metrics_realtime
        (ts, cpu_pct, ram_pct, disk_pct, swap_pct, ram_total_gb, ram_used_gb,
         disk_total_gb, disk_used_gb, disk_free_gb, load_1m, load_5m, load_15m,
         top_processes, services, alerts)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (m["ts"], m["cpu_pct"], m["ram_pct"], m["disk_pct"], m["swap_pct"],
         m["ram_total_gb"], m["ram_used_gb"], m["disk_total_gb"], m["disk_used_gb"],
         m["disk_free_gb"], m["load_1m"], m["load_5m"], m["load_15m"],
         json.dumps(m["top_processes"]), "{}", "[]"))
    # PLUS DE PLAFOND EN LIGNES (15-09). « Garder 2880 lignes » valait 48 h à une mesure par
    # minute ; écrite toutes les 5 s, la table ne gardait que 4 h 20 et la rétention de 7 jours
    # annoncée plus bas n'était jamais atteinte. La purge se fait par le TEMPS, dans
    # run_retention_vacuum.
    conn.commit()
    conn.close()


# ============================================================
# LE SENSORIUM SE SURVEILLE (08-10)
# ============================================================
# Un capteur qui plantait l'écrivait sur stderr, et c'était tout : la table gardait ses vieilles lignes, le
# modèle du monde les servait comme fraîches. Chaque famille note ici sa dernière réussite, sa dernière
# erreur, son nombre de lignes et sa période ; build_world_model en fait des entités « capteur.* ».
# Une famille d'état PERMANENT qui rend soudain zéro ligne alors qu'elle en rendait est suspecte (un capteur
# qui avale ses erreurs) ; une famille INSTANTANÉE (unités en échec, IP bannies) a le droit d'être vide.
_CAPTEURS_JAMAIS_VIDES = {"system_services", "web_sites", "open_ports", "interfaces", "system_mounts", "logiciels",
                          "cassandra_config", "hardware_state", "system_state", "docker_containers", "tailscale_peers",
                          "sysctl_security", "ssl_certificates", "firewall_rules"}


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def noter_capteur(famille: str, ok: bool, n_lignes=None, duree_ms=None, erreur: str = "", periode_s=None):
    try:
        conn = get_conn()
        try:
            r = conn.execute("SELECT n_lignes FROM sensor_health WHERE famille=?", (famille,)).fetchone()
            prec = r[0] if r else None
            now = _utc_iso()
            if ok:
                conn.execute("INSERT INTO sensor_health (famille, periode_s, dernier_ok, n_lignes, n_precedent, duree_ms, erreur) "
                             "VALUES (?,?,?,?,?,?, '') ON CONFLICT(famille) DO UPDATE SET "
                             "periode_s=COALESCE(excluded.periode_s, periode_s), dernier_ok=excluded.dernier_ok, "
                             "n_precedent=n_lignes, n_lignes=excluded.n_lignes, duree_ms=excluded.duree_ms, erreur=''",
                             (famille, periode_s, now, n_lignes, prec, duree_ms))
            else:
                conn.execute("INSERT INTO sensor_health (famille, periode_s, derniere_erreur, erreur, duree_ms) VALUES (?,?,?,?,?) "
                             "ON CONFLICT(famille) DO UPDATE SET periode_s=COALESCE(excluded.periode_s, periode_s), "
                             "derniere_erreur=excluded.derniere_erreur, erreur=excluded.erreur, duree_ms=excluded.duree_ms",
                             (famille, periode_s, now, str(erreur)[:300], duree_ms))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[CAPTEUR] {famille} : {e}", file=sys.stderr)


def releve(table: str, fn, periode_s: int, enregistrer: bool = True):
    """Un relevé mesuré : exécute, chronomètre, enregistre, et note la santé du capteur. Rend les lignes."""
    t0 = time.time()
    try:
        rows = fn()
    except Exception as e:
        noter_capteur(table, False, duree_ms=int((time.time() - t0) * 1000), erreur=str(e), periode_s=periode_s)
        print(f"[CAPTEUR] {table} en échec : {e}", file=sys.stderr)
        return []
    if enregistrer:
        save_many(table, rows if isinstance(rows, list) else [rows] if rows else [])
    noter_capteur(table, True, n_lignes=len(rows) if isinstance(rows, list) else (1 if rows else 0),
                  duree_ms=int((time.time() - t0) * 1000), periode_s=periode_s)
    return rows


# ============================================================
# ANTICIPER (08-10) — la tendance, pas seulement l'instant
# ============================================================
# Un disque à 70 % n'alarme personne ; un disque à 70 % qui prend 4 Go par jour sera plein dans onze jours.
# Les relevés sont gardés : on en tire la pente (moindres carrés), et on ne parle que d'une pente nette —
# assez de points, assez de jours, et une droite qui explique vraiment la courbe (r² ≥ 0,6).
PROJ_DISQUE_JOURS_ALERTE = 30
PROJ_HISTO_JOURS = 30


def _pente(points):
    """(pente par jour, r²) d'une série [(t_jours, y)], ou (None, 0). Le calcul est un POINT D'ÉVOLUTION : points/EC_pente.py."""
    return _point("pente", {"points": points})["valeur"]


def noter_historiques(montages: list):
    """Une ligne par montage et par processus (les 15 plus gros en mémoire, regroupés par nom), toutes les 5 min."""
    now = _utc_iso()
    procs = {}
    for l in (run_cmd(["ps", "-eo", "rss=,comm="], timeout=10) or "").splitlines():
        p = l.split(None, 1)
        if len(p) == 2 and p[0].isdigit():
            procs[p[1].strip()[:40]] = procs.get(p[1].strip()[:40], 0) + int(p[0]) / 1024.0
    gros = sorted(procs.items(), key=lambda x: -x[1])[:15]
    conn = get_conn()
    try:
        conn.executemany("INSERT INTO mounts_history (ts, mountpoint, used_gb, total_gb) VALUES (?,?,?,?)",
                         [(now, m["mountpoint"], m["used_gb"], m["total_gb"]) for m in (montages or [])])
        conn.executemany("INSERT INTO proc_mem_history (ts, nom, rss_mb) VALUES (?,?,?)", [(now, n, round(v, 1)) for n, v in gros])
        limite = (datetime.now(timezone.utc) - timedelta(days=PROJ_HISTO_JOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute("DELETE FROM mounts_history WHERE ts < ?", (limite,))
        conn.execute("DELETE FROM proc_mem_history WHERE ts < ?", (limite,))
        conn.commit()
    finally:
        conn.close()


def _jours_depuis(ts, t0):
    try:
        return (datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S") - t0).total_seconds() / 86400.0
    except Exception:
        return None


def calculer_projections() -> list:
    now = datetime.now().isoformat()
    out = []
    conn = get_conn()
    try:
        t0 = datetime(2026, 1, 1)
        # Disques : jours avant plein, sur 7 jours d'historique (au moins 1 jour couvert)
        depuis = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        montages = {r[0] for r in conn.execute("SELECT DISTINCT mountpoint FROM mounts_history").fetchall()} | {"/"}
        for mp in sorted(montages):
            rows = conn.execute("SELECT ts, used_gb, total_gb FROM mounts_history WHERE mountpoint=? AND ts >= ? ORDER BY ts",
                                (mp, depuis)).fetchall()
            if mp == "/" and (len(rows) < 12 or _jours_depuis(rows[-1][0], t0) - _jours_depuis(rows[0][0], t0) < 1.0):
                # « / » a sept jours de métriques déjà gardées : la tendance existe dès le premier jour
                lim_local = (datetime.now() - timedelta(days=7)).isoformat()
                rows = conn.execute("SELECT ts, disk_used_gb, disk_total_gb FROM metrics_realtime WHERE ts >= ? AND id % 10 = 0 "
                                    "ORDER BY id", (lim_local,)).fetchall()
            pts = [(_jours_depuis(r[0], t0), r[1]) for r in rows if r[1] is not None]
            pts = [p for p in pts if p[0] is not None]
            if len(pts) < 12 or pts[-1][0] - pts[0][0] < 1.0:
                continue
            a, r2 = _pente(pts)
            libre = (rows[-1][2] or 0) - (rows[-1][1] or 0)
            if a is None:
                continue
            if a > 0.05 and r2 >= 0.6:
                jours = libre / a
                sev = "warning" if jours <= _seuil("disque_jours") else "info"
                val = "plein dans ~%d jours (+%.1f Go/jour, %.0f Go libres)" % (jours, a, libre)
            else:
                sev, val = "info", "stable (%+.2f Go/jour)" % a
            out.append({"cle": "disque.%s" % mp, "valeur": val, "severite": sev, "detail": "r2=%.2f" % r2, "last_check": now})
        # Mémoire des processus : une fuite = croissance régulière sur 3 jours, > 10 %/jour et > 50 Mo/jour
        depuis = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for (nom,) in conn.execute("SELECT DISTINCT nom FROM proc_mem_history WHERE ts >= ?", (depuis,)).fetchall():
            rows = conn.execute("SELECT ts, rss_mb FROM proc_mem_history WHERE nom=? AND ts >= ? ORDER BY ts", (nom, depuis)).fetchall()
            pts = [(_jours_depuis(r[0], t0), r[1]) for r in rows]
            pts = [p for p in pts if p[0] is not None]
            if len(pts) < 24 or pts[-1][0] - pts[0][0] < 1.0:
                continue
            a, r2 = _pente(pts)
            moy = sum(p[1] for p in pts) / len(pts)
            if a and a > 50 and moy > 0 and a / moy > 0.10 and r2 >= 0.7:
                out.append({"cle": "memoire.%s" % nom, "severite": "warning", "detail": "r2=%.2f" % r2, "last_check": now,
                            "valeur": "grossit de %.0f Mo/jour depuis %.0f jours (%.0f Mo aujourd'hui) : fuite probable"
                                      % (a, pts[-1][0] - pts[0][0], pts[-1][1])})
        # Certificats : un renouvellement automatique se fait à 30 jours ; à moins de 21, il a raté
        for dom, dl, iss in conn.execute("SELECT domain, days_left, issuer FROM ssl_certificates WHERE days_left IS NOT NULL").fetchall():
            if dl is not None and dl < _seuil("certificat_jours"):
                auto = "let's encrypt" in (iss or "").lower() or "zerossl" in (iss or "").lower() or "r3" == (iss or "").lower()
                if dl <= 0:
                    # Un certificat DÉJÀ expiré sortait de la prévision (0 < dl) et du compteur du tableau de bord : la panne la plus nette
                    # était la seule à ne pas s'afficher.
                    val = "EXPIRÉ%s : le site présente un certificat périmé" % ((" depuis %d j" % -dl) if dl < 0 else " aujourd'hui")
                elif auto:
                    val = "expire dans %d j : le renouvellement automatique aurait dû passer à 30 j" % dl
                else:
                    val = "expire dans %d j : à renouveler à la main" % dl
                out.append({"cle": "certificat.%s" % dom, "severite": "warning", "detail": iss or "", "last_check": now, "valeur": val})
    finally:
        conn.close()
    return out


# ============================================================
# LES SAUVEGARDES MESURÉES (08-10)
# ============================================================
# Une sauvegarde qui échoue ne fait aucun bruit : on l'apprend le jour où on en a besoin. Ici on mesure ce
# qui existe VRAIMENT, sans rien supposer : dossiers de sauvegarde (le fichier le plus récent, sa taille,
# celle du précédent), unités systemd de sauvegarde (dernier passage, résultat), FastPanel, rclone. Et la
# seule question qui compte au jour du sinistre : y a-t-il une copie HORS de cette machine ?
# (Les copies d'avant-évolution et d'avant-déploiement ne sont pas planifiées : leur âge ne dit rien.)
SAUVEGARDE_DOSSIERS = ["/var/lib/cassandra/memory_backups", "/backup", "/backups",
                       "/srv/backup", "/srv/backups", "/var/backups/borg", "/var/backups/restic", "/var/backups/mysql",
                       "/var/backups/fastpanel", "/var/www/backups", "/home/backup", "/home/backups"]
SAUVEGARDE_DOSSIERS_ENV = "CASSANDRA_SAUVEGARDES"     # chemins supplémentaires, séparés par « : »
SAUVEGARDE_AGE_MAX_H = 26
_FS_RESEAU = ("nfs", "nfs4", "cifs", "smb3", "smbfs", "sshfs", "fuse.sshfs", "fuse.rclone", "davfs", "glusterfs", "ceph", "9p")


def _fs_de(chemin: str):
    """(type de système de fichiers, point de montage) qui porte ce chemin."""
    meilleur = ("", "")
    try:
        with open("/proc/mounts") as f:
            for l in f:
                p = l.split()
                if len(p) >= 3 and (chemin == p[1] or chemin.startswith(p[1].rstrip("/") + "/")) and len(p[1]) >= len(meilleur[1]):
                    meilleur = (p[2], p[1])
    except Exception:
        pass
    return meilleur


def _dernier_fichier(dossier: str):
    """Les deux fichiers les plus récents (profondeur 6), en ignorant les fichiers en cours d'écriture."""
    fichiers = []
    base = Path(dossier)
    try:
        for i, f in enumerate(base.rglob("*")):
            if i > 20000:          # un dépôt de sauvegarde de millions de fichiers ne bloque pas le collecteur
                break
            try:
                if len(f.relative_to(base).parts) > 6 or not f.is_file() or f.name.endswith((".tmp", ".part", ".lock")):
                    continue
                st = f.stat()
                fichiers.append((st.st_mtime, st.st_size, str(f)))
            except Exception:
                continue
    except Exception:
        return None, None
    fichiers.sort(reverse=True)
    return (fichiers[0] if fichiers else None), (fichiers[1] if len(fichiers) > 1 else None)


def collect_backups() -> list:
    now = datetime.now().isoformat()
    out = []
    dossiers = list(SAUVEGARDE_DOSSIERS) + [d for d in os.environ.get(SAUVEGARDE_DOSSIERS_ENV, "").split(":") if d]
    for m in ("/mnt", "/media"):          # un disque ou un partage monté là, avec un dossier de sauvegarde
        try:
            for d in Path(m).glob("*/*"):
                if d.is_dir() and re.search(r"(?i)backup|sauvegarde", d.name):
                    dossiers.append(str(d))
        except Exception:
            pass
    vus = set()
    for d in dossiers:
        if d in vus or not os.path.isdir(d):
            continue
        vus.add(d)
        dernier, prec = _dernier_fichier(d)
        if not dernier:
            out.append({"source": d, "type": "dossier", "dernier": "", "age_h": None, "taille_mb": None, "taille_prec_mb": None,
                        "hors_machine": 0, "etat": "vide", "detail": "aucun fichier", "last_check": now})
            continue
        fs, mp = _fs_de(d)
        age_h = (time.time() - dernier[0]) / 3600.0
        t, tp = dernier[1] / 1048576.0, (prec[1] / 1048576.0 if prec else None)
        etat = "ok"
        if age_h > SAUVEGARDE_AGE_MAX_H:
            etat = "trop vieille"
        elif tp and t < 0.5 * tp:
            etat = "taille anormale"
        out.append({"source": d, "type": "dossier", "dernier": datetime.fromtimestamp(dernier[0]).isoformat(timespec="minutes"),
                    "age_h": round(age_h, 1), "taille_mb": round(t, 1), "taille_prec_mb": round(tp, 1) if tp else None,
                    "hors_machine": 1 if fs in _FS_RESEAU else 0, "etat": etat,
                    "detail": "%s sur %s (%s)" % (Path(dernier[2]).name, mp or "?", fs or "?"), "last_check": now})
    # Unités systemd de sauvegarde : dernier passage et résultat
    if _qui("systemctl"):
        noms = run_cmd(["systemctl", "list-units", "--all", "--no-legend", "--plain", "--type=service",
                        "*backup*", "*sauvegarde*", "*borg*", "*restic*", "*duplicity*", "*rsnapshot*", "*bacula*"], timeout=10) or ""
        for l in noms.splitlines():
            u = l.split()[0] if l.split() else ""
            if not u.endswith(".service") or u.startswith(("dpkg-db-backup",)):
                continue
            info = dict(x.split("=", 1) for x in (run_cmd(["systemctl", "show", u, "-p", "Result,ExecMainExitTimestamp,ExecMainStatus"], timeout=5) or "").splitlines() if "=" in x)
            ts = info.get("ExecMainExitTimestamp", "")
            age_h = None
            try:
                age_h = (datetime.now() - datetime.strptime(" ".join(ts.split()[1:3]), "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600.0
            except Exception:
                pass
            ok = info.get("Result") == "success" and info.get("ExecMainStatus", "0") == "0"
            out.append({"source": u[:-8], "type": "unité systemd", "dernier": ts, "age_h": round(age_h, 1) if age_h is not None else None,
                        "taille_mb": None, "taille_prec_mb": None,
                        "hors_machine": 1 if re.search(r"(?i)borg|restic|rclone|duplicity|offsite|distant|s3|b2", u) else 0,
                        "etat": ("ok" if ok and (age_h is None or age_h <= SAUVEGARDE_AGE_MAX_H) else ("trop vieille" if ok else "échec")),
                        "detail": "résultat %s" % info.get("Result", "?"), "last_check": now})
    # FastPanel : sa dernière sauvegarde réussie
    try:
        conn = get_conn()
        try:
            r = conn.execute("SELECT created_at, status, size_mb FROM fastpanel_backups ORDER BY created_at DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        if r and r[0]:
            try:
                age_h = (datetime.now() - datetime.fromisoformat(str(r[0])[:19])).total_seconds() / 3600.0
            except Exception:
                age_h = None
            out.append({"source": "fastpanel", "type": "FastPanel", "dernier": str(r[0])[:16], "age_h": round(age_h, 1) if age_h is not None else None,
                        "taille_mb": r[2], "taille_prec_mb": None, "hors_machine": 0,
                        "etat": "ok" if (str(r[1]).lower() in ("success", "ok", "done", "completed") and (age_h or 0) <= SAUVEGARDE_AGE_MAX_H) else "à vérifier",
                        "detail": "statut %s" % r[1], "last_check": now})
    except Exception:
        pass
    # rclone : une destination distante configurée (le journal dit le reste, dans backup_runs)
    for conf in (Path("/root/.config/rclone/rclone.conf"), Path("/etc/rclone/rclone.conf")):
        if conf.exists():
            try:
                cp = configparser.ConfigParser()
                cp.read(conf)
                for sec in cp.sections():
                    out.append({"source": "rclone:%s" % sec, "type": "rclone", "dernier": "", "age_h": None, "taille_mb": None,
                                "taille_prec_mb": None, "hors_machine": 1, "etat": "configuré",
                                "detail": cp.get(sec, "type", fallback="?"), "last_check": now})
            except Exception:
                pass
    return out


# ============================================================
# CAUSES ET EFFETS (08-10)
# ============================================================
# Une alerte seule dit « nginx est tombé ». Avec ce qui a changé juste avant, elle dit « nginx est tombé
# 2 min après la mise à jour de nginx-common ». Deux pièces : les mouvements de paquets entrent au journal
# des changements (dpkg, dnf), et toute entité qui PASSE en alerte cherche les changements des 30 minutes
# précédentes. On dit « cause probable », jamais « cause » : une coïncidence reste possible.
CAUSES_FENETRE_MIN = 30
_PAQUETS_JOURNAUX = (("dpkg", "/var/log/dpkg.log"), ("dnf", "/var/log/dnf.rpm.log"))   # la forme des lignes : POINT D'ÉVOLUTION (points/EC_sys_formes.py)


def collect_paquets_mouvements() -> int:
    """Les paquets installés, mis à jour ou retirés depuis le dernier passage, au journal des changements."""
    n = 0
    conn = get_conn()
    try:
        for source, chemin in _PAQUETS_JOURNAUX:
            try:
                st = os.stat(chemin)
            except OSError:
                continue
            r = conn.execute("SELECT inode, position FROM paquets_curseur WHERE source=?", (source,)).fetchone()
            pos = 0 if (r is None or r[0] != st.st_ino or st.st_size < (r[1] or 0)) else (r[1] or 0)
            if r is None:
                pos = st.st_size          # premier passage : on part de la fin, on ne date pas un passé qu'on n'a pas vu
            lignes = []
            if st.st_size > pos:
                with open(chemin, "rb") as f:
                    f.seek(pos)
                    bloc = f.read(4 * 1024 * 1024)
                fin = bloc.rfind(b"\n")
                if fin >= 0:
                    lignes = bloc[:fin + 1].decode("utf-8", "replace").splitlines()
                    pos += fin + 1
            for ts, nom, txt in _sys_formes("paquets_lignes", source=source, lignes=lignes):
                conn.execute("INSERT INTO changelog (ts, entity_type, entity_name, change_type, old_value, new_value, severity) "
                             "VALUES (?,?,?,?,?,?,?)", (ts, "paquet", nom, "modified", None, txt, "info"))
                n += 1
            conn.execute("INSERT INTO paquets_curseur (source, inode, position) VALUES (?,?,?) "
                         "ON CONFLICT(source) DO UPDATE SET inode=excluded.inode, position=excluded.position", (source, st.st_ino, pos))
        conn.commit()
    finally:
        conn.close()
    return n


_CAUSES_TYPES = ("config_file", "paquet", "service", "docker", "logiciel", "network", "config", "security", "system", "web")


_CAUSES_NAISSANCE = ("service", "docker", "web", "controle", "ssl", "montage", "stockage", "courriel", "application")


def causes_probables(conn, entite: str, maintenant_local: str = None) -> list:
    """Les changements des 30 minutes qui précèdent, hors bruit (mesures continues, capteurs, prévisions), et hors
    l'entité elle-même. Les plus proches d'abord."""
    t = datetime.fromisoformat(maintenant_local) if maintenant_local else datetime.now()
    depuis = (t - timedelta(minutes=CAUSES_FENETRE_MIN)).isoformat()
    rows = conn.execute(
        "SELECT ts, entity_type, entity_name, change_type, new_value FROM changelog WHERE ts >= ? AND ts <= ? "
        "AND entity_type IN (%s) AND entity_name <> ? ORDER BY ts DESC LIMIT 40" % ",".join("?" * len(_CAUSES_TYPES)),
        [depuis, t.isoformat()] + list(_CAUSES_TYPES) + [entite]).fetchall()
    out = []
    famille = entite.split(".", 1)[0] + "."
    for ts, typ, nom, chg, nv in rows:
        if str(nom or "").startswith(famille) and chg == "added":
            continue                       # une sœur née dans le même relevé n'explique rien
        if nom == "config.fichier":
            continue                       # Cassandra réécrit elle-même son fichier de réglages à chaque écriture
        # Les unités systemd éphémères (timedated, hostnamed, sessions…) naissent et meurent à la demande : leur
        # apparition ou disparition n'explique rien. Seul un service qui CHANGE d'état est une cause plausible.
        if typ == "service" and chg in ("added", "removed"):
            continue
        if len(out) >= 8:
            break
        if typ == "config_file":
            txt = "%s modifié : %s" % (nom, (nv or "")[:140])
        elif typ == "paquet":
            txt = nv or nom
        else:
            txt = "%s %s%s" % (nom, {"added": "apparu", "removed": "disparu", "modified": "a changé"}.get(chg, chg),
                               (" → %s" % nv[:80]) if nv and chg == "modified" else "")
        out.append("%s · %s" % (str(ts)[11:16], txt))
    return out


# ============================================================
# CONTRÔLES DE BOUT EN BOUT (08-10)
# ============================================================
# Un port ouvert n'est pas un service qui marche. Ici on fait ce que ferait un visiteur : une poignée de main
# TLS VÉRIFIÉE sur chaque site (chaîne et nom — un mauvais certificat servi se voit, même si le fichier sur
# disque est bon), la résolution DNS publique de chaque domaine, la bannière des ports de courriel ouverts,
# et la page de connexion de Cassandra. Rien n'envoie de données : on lit ce que le service dit de lui-même.
def _tls_verifie(domaine: str, ip: str = "", port: int = 443):
    import ssl as _ssl
    ctx = _ssl.create_default_context()
    try:
        with socket.create_connection((ip or domaine, port), timeout=6) as sk:
            with ctx.wrap_socket(sk, server_hostname=domaine) as t:
                cert = t.getpeercert()
        fin = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z")
        return True, "certificat valide, %d j restants" % (fin - datetime.now(timezone.utc).replace(tzinfo=None)).days
    except _ssl.SSLCertVerificationError as e:
        return False, "certificat refusé : %s" % (getattr(e, "verify_message", "") or str(e))[:120]
    except Exception as e:
        return False, "pas de TLS : %s" % str(e)[:100]


def _dns_public(domaine: str) -> list:
    if _qui("dig"):
        out = run_cmd(["dig", "+short", "+time=3", "+tries=1", "@1.1.1.1", "A", domaine], timeout=8) or ""
        ips = [l.strip() for l in out.splitlines() if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", l.strip())]
        if ips:
            return ips
    try:
        return sorted({a[4][0] for a in socket.getaddrinfo(domaine, 443, socket.AF_INET)})
    except Exception:
        return []


# La bannière se lit sur la boucle locale SEULEMENT : le certificat n'y est pas vérifié (CERT_NONE), ce qui n'est acceptable que là.
_BANNIERE_HOTE = "127.0.0.1"


def _banniere(port: int, tls: bool) -> str:
    import ssl as _ssl
    if _BANNIERE_HOTE not in ("127.0.0.1", "::1"):
        return "!hôte refusé : la vérification TLS est coupée pour cette sonde"
    try:
        sk = socket.create_connection((_BANNIERE_HOTE, port), timeout=5)
        if tls:
            ctx = _ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = _ssl.CERT_NONE
            sk = ctx.wrap_socket(sk)
        sk.settimeout(5)
        b = sk.recv(256).decode("utf-8", "replace").strip()
        sk.close()
        return b.splitlines()[0][:80] if b else ""
    except Exception as e:
        return "!" + str(e)[:60]


_PORTS_COURRIEL = {25: ("SMTP", False, "220"), 465: ("SMTPS", True, "220"), 587: ("submission", False, "220"),
                   143: ("IMAP", False, "* OK"), 993: ("IMAPS", True, "* OK"), 110: ("POP3", False, "+OK"), 995: ("POP3S", True, "+OK")}


def collect_controles() -> list:
    now = datetime.now().isoformat()
    out = []
    conn = get_conn()
    try:
        sites = conn.execute("SELECT domain, ssl_enabled, listen_ip FROM web_sites").fetchall() if \
            "listen_ip" in {r[1] for r in conn.execute("PRAGMA table_info(web_sites)")} else \
            [(r[0], r[1], "") for r in conn.execute("SELECT domain, ssl_enabled FROM web_sites").fetchall()]
        ports = {int(r[0]) for r in conn.execute("SELECT port FROM open_ports WHERE protocol LIKE 'tcp%'").fetchall() if r[0] is not None}
    finally:
        conn.close()
    # TLS vérifié et DNS public, en parallèle
    def _site(r):
        dom, ssl_on, ip = r[0], r[1], (r[2] or "").strip("[]")
        tls = None
        if ssl_on:
            ok, v = _tls_verifie(dom, ip)
            tls = [bool(ok), v]
        ips = list(_dns_public(dom) or [])
        return _sys_formes("controles_site", dom=dom, tls=tls, ips=ips, now=now)     # la forme : POINT D'ÉVOLUTION (points/EC_sys_formes.py)
    with ThreadPoolExecutor(max_workers=6) as ex:
        for res in ex.map(_site, list(sites)):
            out.extend(res)
    # Cohérence DNS : un domaine qui pointe ailleurs que la majorité des autres
    out = _sys_formes("controles_coherence", out=out)
    # Courriel : la bannière de chaque port ouvert
    for port, (nom, tls, attendu) in _PORTS_COURRIEL.items():
        if port in ports:
            b = _banniere(port, tls)
            out.append(_sys_formes("controle_banniere", service=nom, banniere=b, attendu=attendu, now=now))
    # L'interface de Cassandra : sa page de connexion
    try:
        with open(CASSANDRA_CONFIG, encoding="utf-8") as _f:
            cfg = json.load(_f)
        url = (cfg.get("app_public_url") or cfg.get("base_url") or "").rstrip("/")
    except Exception:
        url = ""
    if url:
        corps = run_cmd(["curl", "-skL", "--max-time", "8", url + "/"], timeout=12) or ""
        ok = _sys_formes("page_de_connexion", corps=corps)
        if not ok:
            time.sleep(3)      # même prudence qu'en sondant les sites : l'instant d'un redémarrage n'est pas une panne
            corps = run_cmd(["curl", "-skL", "--max-time", "8", url + "/"], timeout=12) or ""
            ok = _sys_formes("page_de_connexion", corps=corps)
        out.append(_sys_formes("controle_connexion", ok=bool(ok), url=url, now=now))
    return out


# ============================================================
# LES MESURES QUI MANQUAIENT (08-10)
# ============================================================
# Chaque collecteur rend des lignes {cle, categorie, valeur, severite} ; le modèle du monde les reprend telles
# quelles sous `<cle>`. File d'attente du courrier, connexions SSH ratées, ressources de chaque conteneur,
# renouvellement des certificats, poids des journaux.
def _mesure(cle, cat, val, sev="info"):
    return {"cle": cle, "categorie": cat, "valeur": str(val)[:300], "severite": sev, "last_check": datetime.now().isoformat()}


def collect_file_courriel() -> list:
    """Les messages coincés au départ (exim, postfix) : un serveur qui n'arrive plus à envoyer ne le dit à personne."""
    if _qui("exim"):
        n = (run_cmd(["exim", "-bpc"], timeout=15) or "").strip()
        if n.isdigit():
            n = int(n)
            gel = len([l for l in (run_cmd(["exim", "-bp"], timeout=15) or "").splitlines() if "*** frozen ***" in l]) if n else 0
            return [_mesure("courriel.file_attente", "courriel", "%d message%s en attente (exim)%s" % (n, "s" if n > 1 else "", ", dont %d gelés" % gel if gel else ""),
                            "warning" if n >= 50 or gel else "info")]
    if _qui("postqueue"):
        sortie = run_cmd(["postqueue", "-p"], timeout=15) or ""
        if "Mail queue is empty" in sortie:
            return [_mesure("courriel.file_attente", "courriel", "0 message en attente (postfix)")]
        m = re.search(r"in (\d+) Request", sortie)
        n = int(m.group(1)) if m else 0
        return [_mesure("courriel.file_attente", "courriel", "%d messages en attente (postfix)" % n, "warning" if n >= 50 else "info")]
    return []


def _ssh_echecs_1h() -> list:
    """L'adresse de chaque connexion SSH ratée de l'heure écoulée (une entrée par tentative)."""
    texte = ""
    if _qui("journalctl"):
        for unite in ("ssh", "sshd"):
            texte += run_cmd(["journalctl", "-u", unite, "--since", "-1h", "--no-pager", "-q", "-o", "cat"], timeout=20) or ""
    else:
        for f in ("/var/log/auth.log", "/var/log/secure"):
            try:
                texte += "\n".join(Path(f).read_text(errors="replace").splitlines()[-5000:])
            except Exception:
                pass
    return re.findall(r"(?:Failed password|Invalid user|authentication failure|Connection closed by authenticating user)[^\n]*?from (\d{1,3}(?:\.\d{1,3}){3}|[0-9a-f:]{6,})", texte)


def collect_ssh_echecs() -> list:
    """Connexions SSH ratées sur l'heure écoulée, et les adresses qui insistent le plus."""
    echecs = _ssh_echecs_1h()
    par_ip = {}
    for ip in echecs:
        par_ip[ip] = par_ip.get(ip, 0) + 1
    top = sorted(par_ip.items(), key=lambda x: -x[1])[:3]
    val = "%d échec%s en 1 h" % (len(echecs), "s" if len(echecs) > 1 else "") + ((" · surtout %s" % ", ".join("%s (%d)" % t for t in top)) if top else "")
    return [_mesure("ssh.echecs", "security", val, "warning" if len(echecs) >= 50 else "info")]


def collect_docker_ressources() -> list:
    """CPU et mémoire de chaque conteneur (un instantané, sans flux)."""
    moteur = "docker" if _qui("docker") else ("podman" if _qui("podman") else "")
    if not moteur:
        return []
    out = []
    for l in (run_cmd([moteur, "stats", "--no-stream", "--format", "{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}"], timeout=30) or "").splitlines():
        p = l.split("|")
        if len(p) >= 4:
            try:
                mp = float(p[3].strip().rstrip("%") or 0)
            except ValueError:
                mp = 0
            out.append(_mesure("conteneur_ressources.%s" % p[0].strip(), "resource",
                               "CPU %s · mémoire %s (%s)" % (p[1].strip(), p[2].strip(), p[3].strip()), "warning" if mp >= 90 else "info"))
    return out


def collect_certbot() -> list:
    """Le renouvellement automatique des certificats : dernier passage, résultat, certificats suivis."""
    out = []
    ren = Path("/etc/letsencrypt/renewal")
    n = len(list(ren.glob("*.conf"))) if ren.is_dir() else 0
    if _qui("systemctl"):
        info = dict(x.split("=", 1) for x in (run_cmd(["systemctl", "show", "certbot.service", "-p", "Result,ExecMainExitTimestamp,LoadState"], timeout=5) or "").splitlines() if "=" in x)
        if info.get("LoadState") == "loaded":
            ok = info.get("Result") == "success"
            out.append(_mesure("certbot.renouvellement", "security",
                               "%s · dernier passage %s · %d certificat%s suivi%s" % ("réussi" if ok else "ÉCHEC (" + info.get("Result", "?") + ")",
                                                                                   (info.get("ExecMainExitTimestamp") or "jamais")[:30], n, "s" if n > 1 else "", "s" if n > 1 else ""),
                               "info" if ok else "warning"))
    if not out and n:
        out.append(_mesure("certbot.renouvellement", "security", "%d certificat%s certbot suivi%s (planification hors systemd)" % (n, "s" if n > 1 else "", "s" if n > 1 else "")))
    return out


def collect_journaux_poids() -> list:
    """Le poids des journaux : un journal qui gonfle remplit un disque sans bruit."""
    out = []
    if _qui("journalctl"):
        m = re.search(r"take up ([\d.]+[KMGT])", run_cmd(["journalctl", "--disk-usage"], timeout=10) or "")
        if m:
            out.append(_mesure("journaux.journald", "resource", "%so sur le disque" % m.group(1), "warning" if m.group(1).endswith(("G", "T")) and float(m.group(1)[:-1]) >= 4 else "info"))
    gros = []
    try:
        for f in Path("/var/log").rglob("*"):
            try:
                if f.is_file() and f.stat().st_size >= 500 * 1048576:
                    gros.append((f.stat().st_size, str(f)))
            except Exception:
                continue
    except Exception:
        pass
    gros.sort(reverse=True)
    out.append(_mesure("journaux.fichiers_lourds", "resource",
                       ("; ".join("%s (%.1f Go)" % (pth, t / 1073741824) for t, pth in gros[:3])) if gros else "aucun fichier de plus de 500 Mo dans /var/log",
                       "warning" if gros and gros[0][0] >= 2 * 1073741824 else "info"))
    return out


# CE QUI EST EXPOSÉ AU MONDE (08-10). Un port ouvert ne dit pas QUI peut l'atteindre. On classe chaque port TCP
# à l'écoute par son adresse de liaison (machine seule, réseau local, Tailscale, toutes les interfaces), puis on
# frappe à l'IP publique — celle vers laquelle pointent les sites en direct — pour voir ce que la box laisse
# passer. C'est une vue de l'intérieur, en boucle par la box : elle dit ce qui est redirigé, pas ce qu'un
# pare-feu en amont bloquerait encore.
_PORTS_SENSIBLES = {22: "SSH", 23: "Telnet", 3306: "MySQL", 5432: "PostgreSQL", 6379: "Redis", 27017: "MongoDB",
                    2375: "Docker (API nue)", 2376: "Docker", 9200: "Elasticsearch", 11211: "Memcached",
                    5900: "VNC", 3389: "Bureau à distance", 8888: "panneau FastPanel", 9000: "Cassandra"}
_CLOUDFLARE_RE = re.compile(r"^(104\.(1[6-9]|2[0-9]|3[01])\.|172\.(6[4-9]|7[01])\.|173\.245\.|188\.114\.|190\.93\.|197\.234\.|198\.41\.|162\.15[89]\.|141\.101\.|108\.162\.|131\.0\.7[2-5]\.)")


def _ip_publique() -> str:
    """L'IP publique de la machine, sans service tiers : celle vers laquelle pointent les sites servis en direct
    (hors Cloudflare), relevée par les contrôles DNS."""
    try:
        conn = get_conn()
        try:
            rows = conn.execute("SELECT valeur FROM controles WHERE nom LIKE 'dns.%' AND ok=1").fetchall()
        finally:
            conn.close()
    except Exception:
        return ""
    compte = {}
    for (v,) in rows:
        for ip in re.findall(r"\d{1,3}(?:\.\d{1,3}){3}", v or ""):
            if not _CLOUDFLARE_RE.match(ip) and not ip.startswith(("10.", "192.168.", "127.")):
                compte[ip] = compte.get(ip, 0) + 1
    return max(compte, key=compte.get) if compte else ""


def collect_exposition() -> list:
    now = datetime.now().isoformat()
    ecoute = _sys_formes("ecoute_ss", texte=run_cmd(["ss", "-ltnpH"], timeout=10) or "")
    ip_pub = _ip_publique()
    candidats = _sys_formes("ports_a_sonder", ecoute=ecoute)
    # CE QUE LE PARE-FEU EN FAIT (09-10) : « réseau (toutes les interfaces) » mentait dès que le pare-feu filtre.
    pf4 = _pf_verdict((run_cmd(["iptables", "-S"], timeout=10) or "").splitlines()) if _qui("iptables") else None
    pf6 = _pf_verdict((run_cmd(["ip6tables", "-S"], timeout=10) or "").splitlines()) if _qui("ip6tables") else None

    def frappe(port):
        if not ip_pub:
            return port, None
        try:
            with socket.create_connection((ip_pub, port), timeout=2):
                return port, True
        except Exception:
            return port, False
    publics = {}
    with ThreadPoolExecutor(max_workers=16) as ex:
        for port, ouvert in ex.map(frappe, candidats):
            publics[port] = ouvert
    return _sys_formes("exposition", ecoute=ecoute, publics=[[p, o] for p, o in publics.items()], pf4=pf4, pf6=pf6, ip_pub=ip_pub, now=now)


# LA SANTÉ DES APPLICATIONS (08-10) : le serveur va bien, mais les sites servent-ils des erreurs ? MySQL
# rame-t-il ? Les modèles d'IA de Cassandra répondent-ils, et en combien de temps ?
_ACCES_RE = re.compile(r'\[(\d{2})/(\w{3})/(\d{4}):(\d{2}):(\d{2}):(\d{2}) [^\]]*\] "[^"]*" (\d{3}) ')
_MOIS = {m: i + 1 for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"))}


def _trafic_heure(chemin: str):
    """(requêtes, 4xx, 5xx) de la dernière heure, lus dans la queue du journal d'accès (format combiné)."""
    try:
        taille = os.path.getsize(chemin)
        with open(chemin, "rb") as f:
            f.seek(max(0, taille - 4 * 1048576))
            lignes = f.read().decode("utf-8", "replace").splitlines()
    except Exception:
        return None
    limite = datetime.now() - timedelta(hours=1)
    n = e4 = e5 = 0
    robots, e5_redem, effractions, refusees = {}, 0, 0, 0
    redemarrages = _cassandra_demarrages()
    for l in reversed(lignes):
        m = _ACCES_RE.search(l)
        if not m:
            continue
        try:
            t = datetime(int(m.group(3)), _MOIS.get(m.group(2), 1), int(m.group(1)), int(m.group(4)), int(m.group(5)), int(m.group(6)))
        except Exception:
            continue
        if t < limite:
            break
        n += 1
        c = m.group(7)
        if c.startswith("5"):
            # Un 502 dans les deux minutes qui suivent un démarrage de Cassandra : son redémarrage, pas une panne.
            if c in ("502", "503", "504") and any(0 <= (t - d).total_seconds() <= 120 for d in redemarrages):
                e5_redem += 1
            else:
                e5 += 1
        elif c.startswith("4"):
            e4 += 1
        req = l.split('"', 2)[1] if l.count('"') >= 2 else ""
        if _EFFRACTION_RE.search(req):
            effractions += 1
        # UNE CONNEXION REFUSÉE : WordPress rend 200 à un mot de passe faux (302 quand il réussit), Cassandra
        # 401, Vaultwarden 400 sur son jeton.
        elif ((req.startswith("POST /wp-login.php") and c == "200") or (req.startswith("POST /api/login") and c == "401")
              or (req.startswith("POST /identity/connect/token") and c == "400") or (req.startswith("POST /admin") and c == "401")):
            refusees += 1
        ua = l.rsplit('"', 2)[-2] if l.count('"') >= 2 else ""
        rb = _ROBOT_RE.search(ua)
        if rb:
            nom = rb.group(0)
            robots[nom] = robots.get(nom, 0) + 1
    return n, e4, e5, robots, e5_redem, effractions, refusees


# Ce qui ne s'appelle que pour forcer une porte : secrets, dépôts, greffons piratés, failles connues.
_EFFRACTION_RE = re.compile(r"(?i)^(GET|POST|HEAD) \S*(\.env\b|/\.git/|wp-config\.php|/wp-content/plugins/[^/ ]+/(up|shell|x|fix)\.php|"
                            r"eval-stdin\.php|/vendor/phpunit|/cgi-bin/|\.\./|/xmlrpc\.php|/phpmyadmin|/pma/|/boaform|/HNAP1)")


# Les robots qui se nomment : moteurs, réseaux sociaux, IA. Un robot qui se cache n'est pas compté.
_ROBOT_RE = re.compile(r"(?i)(meta-externalagent|facebookexternalhit|Googlebot|bingbot|GPTBot|ChatGPT-User|ClaudeBot|"
                       r"Claude-User|PerplexityBot|Amazonbot|Applebot|Bytespider|YandexBot|AhrefsBot|SemrushBot|"
                       r"MJ12bot|DotBot|PetalBot|DuckDuckBot|Baiduspider|CCBot|[\w.-]*(?:bot|crawler|spider)\b)")


def _cassandra_demarrages() -> list:
    """Les démarrages du service Cassandra dans l'heure (heure locale), lus au journal de systemd."""
    out = []
    try:
        unite = (_unite_noyau() or "cassandra.service").replace(".service", "")
        t = run_cmd(["journalctl", "-u", unite, "--since", "-65min", "-o", "short-iso", "--no-pager",
                     "-g", "Started"], timeout=8) or ""
        for l in t.splitlines():
            m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", l)
            if m:
                out.append(datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        pass
    return out


def _journaux_acces() -> dict:
    """{site: chemin du journal d'accès} — ceux d'un panneau (un par site, FastPanel), puis nginx et apache."""
    journaux = {}
    for f in Path("/var/www").glob("*/data/logs/*-frontend.access.log"):
        journaux[f.name[:-len("-frontend.access.log")]] = str(f)
    for base in ("/var/log/nginx", "/var/log/apache2", "/var/log/httpd"):
        for f in Path(base).glob("*access*.log") if Path(base).is_dir() else []:
            nom = re.sub(r"[._-]?access\.log$", "", f.name) or f.name
            if nom not in journaux and nom not in ("", "access", "other_vhosts"):
                journaux[nom] = str(f)
    return journaux


# ── L'HISTORIQUE DES ATTAQUES (10-10) ────────────────────────────────────────────────────────────────────
# L'onglet Sécurité › En images trace les attaques jour par jour et heure par heure. Relire dix jours de
# journaux prend deux minutes : le collecteur tient donc des totaux, en ne lisant que les lignes NOUVELLES de
# chaque journal (inode + position gardés dans world_meta ; une rotation se finit dans le « .1 », même
# inode). Au premier passage, les journaux archivés (.1, .N.gz) remplissent le passé, une fois.
_SECU_LIGNE = re.compile(r'^(\S+) \S+ \S+ \[(\d\d)/(\w{3})/(\d{4}):(\d\d):[^\]]*\] "([^"]*)" (\d{3}) \S+ "[^"]*" "([^"]*)"')
_SECU_GARDE_JOURS = 400
_SECU_VERROU = threading.Lock()


def _secu_tables(k):
    k.execute("CREATE TABLE IF NOT EXISTS secu_jour (jour TEXT, site TEXT, requetes INTEGER DEFAULT 0, robots INTEGER DEFAULT 0, "
              "sondes INTEGER DEFAULT 0, refus INTEGER DEFAULT 0, erreurs5 INTEGER DEFAULT 0, PRIMARY KEY (jour, site))")
    k.execute("CREATE TABLE IF NOT EXISTS secu_heure (jour TEXT, heure INTEGER, attaques INTEGER DEFAULT 0, PRIMARY KEY (jour, heure))")
    k.execute("CREATE TABLE IF NOT EXISTS secu_chemin (jour TEXT, chemin TEXT, n INTEGER DEFAULT 0, PRIMARY KEY (jour, chemin))")
    k.execute("CREATE TABLE IF NOT EXISTS secu_ip (jour TEXT, ip TEXT, n INTEGER DEFAULT 0, PRIMARY KEY (jour, ip))")
    k.execute("CREATE TABLE IF NOT EXISTS secu_robot (jour TEXT, site TEXT, robot TEXT, n INTEGER DEFAULT 0, PRIMARY KEY (jour, site, robot))")
    k.execute("CREATE TABLE IF NOT EXISTS world_meta (cle TEXT PRIMARY KEY, valeur TEXT)")


_SECU_MAISON = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16",
                "::1/128", "fc00::/7", "fe80::/10")


import ipaddress as _ipaddress

_SECU_RESEAUX = [_ipaddress.ip_network(n) for n in _SECU_MAISON]


@lru_cache(maxsize=8192)
def _secu_maison(ip: str) -> bool:
    """Les réseaux locaux, Tailscale, la boucle — nommés un à un : « is_private » de Python range aussi les plages de documentation et
    quelques plages réservées parmi les privées. Les réseaux sont construits UNE fois et la réponse est gardée par adresse : avant,
    neuf réseaux étaient reconstruits deux fois pour CHAQUE ligne de journal (des millions d'appels au premier passage)."""
    try:
        a = _ipaddress.ip_address(ip)
    except ValueError:
        return True
    return any(n.version == a.version and a in n for n in _SECU_RESEAUX)


def _secu_compter(site: str, lignes, acc: dict):
    """Ajoute aux accumulateurs les lignes d'un journal (format combiné)."""
    for l in lignes:
        m = _SECU_LIGNE.match(l)
        if not m:
            continue
        ip, dd, mo, yy, hh, req, c, ua = m.groups()
        if _secu_maison(ip):
            continue
        jour = "%s-%02d-%s" % (yy, _MOIS.get(mo, 0), dd)
        j = acc["jour"].setdefault((jour, site), [0, 0, 0, 0, 0])
        j[0] += 1
        rb = _ROBOT_RE.search(ua)
        if rb:
            j[1] += 1
            cle = (jour, site, rb.group(0).lower()[:40])
            acc.setdefault("robot", {})[cle] = acc.setdefault("robot", {}).get(cle, 0) + 1
        if c.startswith("5"):
            j[4] += 1
        attaque = False
        if _EFFRACTION_RE.search(req):
            j[2] += 1
            attaque = True
            p = req.split(" ")[1] if " " in req else req
            p = "/" + p.split("?")[0].lstrip("/").split("/")[0][:60]
            acc["chemin"][(jour, p)] = acc["chemin"].get((jour, p), 0) + 1
        elif ((req.startswith("POST /wp-login.php") and c == "200") or (req.startswith("POST /api/login ") and c == "401")
              or (req.startswith("POST /identity/connect/token") and c == "400") or (req.startswith("POST /admin") and c == "401")
              or (req.startswith("POST /xmlrpc.php") and c in ("200", "403"))):
            j[3] += 1
            attaque = True
        if attaque:
            acc["heure"][(jour, int(hh))] = acc["heure"].get((jour, int(hh)), 0) + 1
            acc["ip"][(jour, ip)] = acc["ip"].get((jour, ip), 0) + 1


def _secu_ecrire(k, acc: dict):
    for (jour, site), v in acc["jour"].items():
        k.execute("INSERT INTO secu_jour (jour, site, requetes, robots, sondes, refus, erreurs5) VALUES (?,?,?,?,?,?,?) "
                  "ON CONFLICT(jour, site) DO UPDATE SET requetes=requetes+excluded.requetes, robots=robots+excluded.robots, "
                  "sondes=sondes+excluded.sondes, refus=refus+excluded.refus, erreurs5=erreurs5+excluded.erreurs5", (jour, site, *v))
    for (jour, h), n in acc["heure"].items():
        k.execute("INSERT INTO secu_heure (jour, heure, attaques) VALUES (?,?,?) ON CONFLICT(jour, heure) DO UPDATE SET attaques=attaques+excluded.attaques", (jour, h, n))
    for (jour, p), n in acc["chemin"].items():
        k.execute("INSERT INTO secu_chemin (jour, chemin, n) VALUES (?,?,?) ON CONFLICT(jour, chemin) DO UPDATE SET n=n+excluded.n", (jour, p, n))
    for (jour, site, robot), n in acc.get("robot", {}).items():
        k.execute("INSERT INTO secu_robot (jour, site, robot, n) VALUES (?,?,?,?) ON CONFLICT(jour, site, robot) DO UPDATE SET n=n+excluded.n",
                  (jour, site, robot, n))
    for (jour, ip), n in acc["ip"].items():
        k.execute("INSERT INTO secu_ip (jour, ip, n) VALUES (?,?,?) ON CONFLICT(jour, ip) DO UPDATE SET n=n+excluded.n", (jour, ip, n))


_SECU_BLOC = 32 * 1024 * 1024        # octets lus d'un coup dans un journal en clair


def _secu_blocs(chemin: str, debut: int = 0):
    """Rend (lignes, position de fin) bloc par bloc (32 Mio au plus) d'un journal en clair, à partir de l'octet `debut`. La fin est
    celle de la dernière ligne COMPLÈTE : une ligne en cours d'écriture est relue au prochain passage. Avant, `f.read()` montait un
    journal de plusieurs Go en mémoire d'un coup, dans un processus root."""
    with open(chemin, "rb") as f:
        pos = debut
        while True:
            f.seek(pos)
            data = f.read(_SECU_BLOC)
            if not data:
                return
            if not data.endswith(b"\n"):
                coupe = data.rfind(b"\n") + 1
                if coupe == 0:
                    if len(data) < _SECU_BLOC:
                        return                  # une ligne en cours d'écriture
                    coupe = len(data)           # une ligne démesurée : on la franchit
                data = data[:coupe]
            pos += len(data)
            yield data.decode("utf-8", "replace").splitlines(), pos


def _secu_lignes_gz(chemin: str):
    import gzip
    with gzip.open(chemin, "rt", errors="replace") as f:
        for ligne in f:
            yield ligne


def _secu_compter_fichier(site: str, chemin: str, debut: int, acc: dict) -> int:
    """Ajoute à `acc` les lignes de `chemin` (gzip : en flux) à partir de l'octet `debut` ; rend la position de fin."""
    if chemin.endswith(".gz"):
        _secu_compter(site, _secu_lignes_gz(chemin), acc)
        return 0
    fin = debut
    for lignes, fin in _secu_blocs(chemin, debut):
        _secu_compter(site, lignes, acc)
    return fin


def collect_securite_historique() -> list:
    """Avance les totaux d'attaques avec les lignes nouvelles de chaque journal d'accès. Ne rend aucune mesure :
    il nourrit secu_jour, secu_heure, secu_chemin et secu_ip, que lit l'onglet Sécurité › En images."""
    import glob
    if _SECU_VERROU is not None and not _SECU_VERROU.acquire(blocking=False):
        return []
    try:
        k = get_conn()
        try:
            _secu_tables(k)
            etat = {r[0][9:]: r[1] for r in k.execute("SELECT cle, valeur FROM world_meta WHERE cle LIKE 'secu_log:%'")}
            premier = not etat
            for site, chemin in _journaux_acces().items():
                acc = {"jour": {}, "heure": {}, "chemin": {}, "ip": {}, "robot": {}}
                try:
                    st = os.stat(chemin)
                except OSError:
                    continue
                ino, pos = (etat.get(chemin) or "0:0").split(":")
                ino, pos = int(ino), int(pos)
                if premier or not etat.get(chemin):
                    # Le passé, une fois : les archives (les plus vieilles d'abord), puis le journal en entier.
                    for a in sorted(glob.glob(chemin + ".*"), key=lambda x: -int(re.findall(r"\.(\d+)", x)[-1]) if re.findall(r"\.(\d+)", x) else 0):
                        try:
                            _secu_compter_fichier(site, a, 0, acc)
                        except Exception:
                            pass
                    pos = 0
                elif ino != st.st_ino:
                    # Rotation : la fin de l'ancien journal est dans le « .1 » (même inode), puis le neuf depuis le début.
                    un = chemin + ".1"
                    try:
                        if os.stat(un).st_ino == ino:
                            _secu_compter_fichier(site, un, pos, acc)
                    except OSError:
                        pass
                    pos = 0
                elif st.st_size < pos:
                    pos = 0                                  # tronqué sur place
                fin = _secu_compter_fichier(site, chemin, pos, acc)
                _secu_ecrire(k, acc)
                k.execute("INSERT OR REPLACE INTO world_meta (cle, valeur) VALUES (?,?)", ("secu_log:" + chemin, "%d:%d" % (st.st_ino, fin)))
                k.commit()
            limite = (datetime.now() - timedelta(days=_SECU_GARDE_JOURS)).strftime("%Y-%m-%d")
            for t in ("secu_jour", "secu_heure", "secu_chemin", "secu_ip", "secu_robot"):
                k.execute("DELETE FROM %s WHERE jour < ?" % t, (limite,))
            k.commit()
        finally:
            k.close()
    finally:
        if _SECU_VERROU is not None:
            _SECU_VERROU.release()
    return []


# ============================================================
# CASSANDRA V19, VUE DU DEHORS (31-10)
# ============================================================
# Le noyau V19 n'a ni cassandra.service ni cassandra_memory.db : il tourne en cassandra-noyau.service, range ses bases dans
# <données>/noyau.db et <données>/modules/<module>.db, et se déploie par versions (<racine>/releases/…, lien « current »).
# Le démon tourne en root à côté du noyau : il voit ce que le noyau ne peut pas dire de lui-même — qu'il est arrêté, figé ou
# remplacé, que ses bases sont abîmées, que le code en service n'est plus celui qui a été scellé, que le courtier root est
# intact. Chaque relevé garde sa clé (noyau.*, store.*, code.*, courtier.*) : une clé qui disparaît se voit au changelog.
UNITES_NOYAU = tuple(u.strip() for u in (os.environ.get("SENSORIUM_UNITE_NOYAU") or "cassandra-noyau.service,cassandra.service").split(",") if u.strip())
RACINE_V19 = os.environ.get("SENSORIUM_RACINE_V19") or "/var/cassandra"
DONNEES_V19 = os.environ.get("SENSORIUM_DONNEES_V19") or os.path.join(RACINE_V19, "donnees")
CONFIG_V19 = os.environ.get("SENSORIUM_CONFIG_V19") or os.path.join(RACINE_V19, "config")
UTILISATEURS_V19 = os.environ.get("SENSORIUM_UTILISATEURS_V19") or "/var/www"
LIBEXEC_V19 = os.environ.get("SENSORIUM_LIBEXEC_V19") or "/usr/libexec/cassandra"
URL_NOYAU_FORCEE = (os.environ.get("SENSORIUM_URL_NOYAU") or "").rstrip("/")
V19_VERIF_BASE_S = 6 * 3600          # une base se revérifie (PRAGMA quick_check) au plus toutes les 6 h
V19_VERIF_BASE_MAX_S = 300           # le temps qu'une base peut prendre (en arrière-plan : jamais sur le chemin d'un relevé)
V19_VERIF_TOTAL_S = 1500             # et toutes ensemble, par passe
V19_VERIF_MAX_OCTETS = 2 << 30       # au-delà de 2 Gio, on ne la parcourt pas d'ici : l'en-tête et la taille parlent
V19_CODE_PERIODE_S = 1800            # le code scellé se revérifie toutes les 30 min, et à chaque changement de version
# Les seuils réglés depuis l'écran : le module les pose, par le courtier, dans ce fichier (écrit par root) ; le démon le relit quand il change. Défauts = ce que le démon faisait avant.
SEUILS_FICHIER = os.environ.get("SENSORIUM_SEUILS") or os.path.join(CONFIG_V19, "sensorium-seuils.json")
SEUILS_BORNES = {"certificat_jours": (21, 3, 90), "disque_jours": (30, 1, 120), "lenteur_ms": (3000, 500, 30000), "espace_min_pct": (8, 1, 50), "sauvegarde_max_h": (72, 6, 720), "activite_max_h": (6, 1, 72)}
_SEUILS = {"mtime": None, "v": {}}


def _seuil(nom: str) -> int:
    """La valeur d'un seuil : celle du fichier si elle est entière et dans ses bornes, sinon le défaut. Un fichier absent, illisible ou à moitié faux ne dérègle rien."""
    defaut, lo, hi = SEUILS_BORNES[nom]
    try:
        mt = os.stat(SEUILS_FICHIER).st_mtime
        if mt != _SEUILS["mtime"]:
            with open(SEUILS_FICHIER, encoding="utf-8") as f:
                brut = json.load(f)
            _SEUILS.update(mtime=mt, v=brut if isinstance(brut, dict) else {})
    except (OSError, ValueError):
        _SEUILS.update(mtime=None, v={})
    v = _SEUILS["v"].get(nom, defaut)
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else defaut

_V19_UNITE = {"t": 0.0, "u": None}
_V19_VERIF: dict = {}                # chemin -> (heure de la vérification, résultat)
_V19_CODE = {"t": 0.0, "release": None, "res": None, "verrou": threading.Lock()}
_V19_INTEGRITE = {"verrou": threading.Lock(), "travail": None}


def _v19_age(sec) -> str:
    sec = max(0, int(sec))
    if sec < 90:
        return "%d s" % sec
    if sec < 5400:
        return "%d min" % round(sec / 60)
    if sec < 172800:
        return "%d h" % round(sec / 3600)
    return "%d j" % round(sec / 86400)


def _v19_octets(n) -> str:
    n = float(n)
    if n < 1024:
        return "%d o" % n
    for u in ("Ko", "Mo", "Go"):
        n /= 1024
        if n < 1024 or u == "Go":
            return ("%.1f %s" % (n, u)).replace(".", ",")


def _unite_noyau():
    """Le nom de l'unité systemd du noyau : cassandra-noyau.service (V19), à défaut cassandra.service (V18) — la première qui existe, None sinon."""
    if time.time() - _V19_UNITE["t"] < 300:
        return _V19_UNITE["u"]
    trouvee = None
    for u in UNITES_NOYAU:
        rc, out, _ = run_cmd_ex(["systemctl", "show", u, "-p", "LoadState", "--value"], timeout=5)
        if rc == 0 and out.strip() == "loaded":
            trouvee = u
            break
    _V19_UNITE["t"], _V19_UNITE["u"] = time.time(), trouvee
    return trouvee


def _props_unite(unite, noms) -> dict:
    rc, out, _ = run_cmd_ex(["systemctl", "show", unite, "-p", ",".join(noms)], timeout=5)
    if rc != 0:
        return {}
    return dict(l.split("=", 1) for l in out.splitlines() if "=" in l)


def _url_noyau(unite) -> str:
    """Où le noyau écoute : $SENSORIUM_URL_NOYAU, sinon CASSANDRA_ECOUTE de son unité, sinon 127.0.0.1:9000."""
    if URL_NOYAU_FORCEE:
        return URL_NOYAU_FORCEE
    env = _props_unite(unite, ("Environment",)).get("Environment", "") if unite else ""
    m = re.search(r"CASSANDRA_ECOUTE=([^\s\"']+)", env)
    hote, _, port = (m.group(1) if m else "127.0.0.1:9000").rpartition(":")
    if hote in ("", "0.0.0.0", "::", "[::]"):
        hote = "127.0.0.1"
    return "http://%s:%s" % (hote, port if port.isdigit() else "9000")


def _sonde_noyau(url, timeout=5):
    """(code HTTP ou None, millisecondes, corps lu (64 Kio au plus), erreur)."""
    import urllib.request
    import urllib.error
    t = time.monotonic()
    ouvreur = urllib.request.build_opener(urllib.request.ProxyHandler({}))       # le noyau est local : jamais par un proxy
    try:
        with ouvreur.open(urllib.request.Request(url, headers={"User-Agent": "sensorium"}), timeout=timeout) as r:
            return r.status, int((time.monotonic() - t) * 1000), r.read(65536), ""
    except urllib.error.HTTPError as e:
        return e.code, int((time.monotonic() - t) * 1000), b"", ""
    except Exception as e:
        return None, int((time.monotonic() - t) * 1000), b"", str(e)[:120]


def _release_courante() -> str:
    """Le nom de la version en service : la cible du lien <racine>/current (releases/<nom>)."""
    try:
        return os.path.basename(os.path.realpath(os.path.join(RACINE_V19, "current")))
    except OSError:
        return ""


def _noyau_v19_present() -> bool:
    return _unite_noyau() is not None


def collect_noyau_v19() -> list:
    """Le noyau, vu du dehors : son unité, sa réponse HTTP, sa version, ses redémarrages, l'activité de sa base, la place qui lui reste."""
    out = []
    unite = _unite_noyau()
    if not unite:
        return [_mesure("noyau.service", "application", "aucune unité de Cassandra trouvée (%s) : le noyau est-il installé ?" % ", ".join(UNITES_NOYAU),
                        "warning" if os.path.isdir(os.path.join(RACINE_V19, "current")) else "info")]
    p = _props_unite(unite, ("ActiveState", "SubState", "Result", "MainPID", "MemoryCurrent", "NRestarts", "ActiveEnterTimestamp"))
    actif = p.get("ActiveState") == "active"
    try:
        mo = int(p.get("MemoryCurrent", "")) / 1048576.0
        mo = mo if mo < 1 << 40 else 0          # « [not set] » vaut 2^64 - 1
    except ValueError:
        mo = 0
    nrest = int(p["NRestarts"]) if str(p.get("NRestarts", "")).isdigit() else 0
    morceaux = ["%s (%s)" % (p.get("ActiveState", "?"), p.get("SubState", "?"))]
    if actif:
        if str(p.get("MainPID", "0")) not in ("", "0"):
            morceaux.append("PID %s" % p["MainPID"])
        if mo:
            morceaux.append("%.0f Mo de RAM" % mo)
        morceaux.append("%d redémarrage(s) automatique(s)" % nrest)
        if p.get("ActiveEnterTimestamp"):
            morceaux.append("démarrée %s" % p["ActiveEnterTimestamp"][:30])
    elif p.get("Result") not in (None, "", "success"):
        morceaux.append("résultat : %s" % p["Result"])
    out.append(_mesure("noyau.service", "application", " · ".join(morceaux) + " · unité %s" % unite,
                       "warning" if (not actif or nrest >= 3 or mo >= 4096) else "info"))
    if actif:
        url = _url_noyau(unite)
        code, ms, corps, err = _sonde_noyau(url + "/api/sante")
        version, ok = "", False
        if code == 200:
            try:
                d = json.loads(corps.decode("utf-8", "replace"))
                ok, version = bool(d.get("ok")), str(d.get("version") or "")[:40]
            except (ValueError, AttributeError):
                pass
        if ok:
            out.append(_mesure("noyau.http", "application", "répond en %d ms (%s)" % (ms, url), "warning" if ms >= _seuil("lenteur_ms") else "info"))
        elif code is None:
            out.append(_mesure("noyau.http", "application", "ne répond pas sur %s : %s" % (url, err or "délai dépassé"), "warning"))
        else:
            out.append(_mesure("noyau.http", "application", "répond %s sur %s/api/sante, au lieu d'un 200 lisible" % (code, url), "warning"))
        rel = _release_courante()
        out.append(_mesure("noyau.version", "application", "noyau %s · version déployée %s" % (version or "inconnu", rel or "inconnue"), "info"))
        code, ms, corps, err = _sonde_noyau(url + "/")
        if code == 200 and b"<html" in corps.lower():
            out.append(_mesure("noyau.page", "application", "la page de connexion se sert en %d ms" % ms, "warning" if ms >= _seuil("lenteur_ms") else "info"))
        else:
            out.append(_mesure("noyau.page", "application", "la page de connexion ne se sert pas : %s" % (("code %s" % code) if code else (err or "pas de réponse")), "warning"))
    # démarrages dans l'heure : un noyau qui repart en boucle répond parfois juste assez pour que la sonde passe
    dem = _cassandra_demarrages()
    out.append(_mesure("noyau.demarrages", "application", "%d démarrage(s) dans l'heure" % len(dem), "warning" if len(dem) >= 3 else "info"))
    # l'activité de sa base : un noyau dont rien n'est écrit depuis des heures ne fait plus rien
    f = os.path.join(DONNEES_V19, "noyau.db")
    try:
        recent = max(os.stat(x).st_mtime for x in (f, f + "-wal") if os.path.exists(x))
        age = time.time() - recent
        out.append(_mesure("noyau.activite", "application", "dernière écriture dans la base du noyau il y a %s" % _v19_age(age),
                           "warning" if (actif and age > _seuil("activite_max_h") * 3600) else "info"))
    except (OSError, ValueError):
        if os.path.isdir(DONNEES_V19):
            out.append(_mesure("noyau.activite", "application", "la base du noyau (%s) est introuvable" % f, "warning"))
    # la place qui reste là où il écrit
    try:
        st = os.statvfs(DONNEES_V19)
        libre, total = st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
        pct = 100.0 * libre / total if total else 100.0
        out.append(_mesure("noyau.espace", "application", "%s libres sur %s (%.0f %%)" % (_v19_octets(libre), _v19_octets(total), pct),
                           "warning" if (libre < 2 << 30 or pct < _seuil("espace_min_pct")) else "info"))
    except (OSError, AttributeError):
        pass
    # les copies de sauvegarde des données de Cassandra
    d = os.path.join(DONNEES_V19, "sauvegardes")
    if os.path.isdir(d):
        try:
            fs = [os.stat(os.path.join(d, n)) for n in os.listdir(d)]
            if fs:
                age = time.time() - max(s.st_mtime for s in fs)
                out.append(_mesure("noyau.sauvegarde", "application", "dernière copie des données de Cassandra il y a %s" % _v19_age(age), "warning" if age > _seuil("sauvegarde_max_h") * 3600 else "info"))
            else:
                out.append(_mesure("noyau.sauvegarde", "application", "aucune copie dans %s" % d, "info"))
        except OSError:
            pass
    return out


# ---------- les bases de Cassandra ----------
def _bases_v19() -> list:
    """[(clé, chemin)] : la base du noyau, celles du rejeu et de l'évolution, puis une par module."""
    res = []
    d = Path(DONNEES_V19)
    for nom in ("noyau", "rejeu", "evolution"):
        if (d / (nom + ".db")).is_file():
            res.append(("store." + nom, d / (nom + ".db")))
    if (d / "modules").is_dir():
        for f in sorted((d / "modules").glob("*.db")):
            res.append(("store.module." + f.stem, f))
    return res


def _inspecter_base(f) -> dict:
    """Ce qu'on lit d'une base SANS la rouvrir : taille, journal WAL, âge, et son en-tête (SQLite format 3, taille de page, fichier tronqué ?)."""
    f = Path(f)
    st = f.stat()
    r = {"taille": st.st_size, "wal": 0, "mtime": st.st_mtime, "defaut": ""}
    try:
        w = os.stat(str(f) + "-wal")
        r["wal"], r["mtime"] = w.st_size, max(r["mtime"], w.st_mtime)
    except OSError:
        pass
    try:
        with open(f, "rb") as fh:
            h = fh.read(100)
    except OSError as e:
        r["defaut"] = "illisible : %s" % str(e)[:80]
        return r
    if st.st_size == 0:
        r["defaut"] = "vide (0 octet)"
    elif len(h) < 100 or h[:16] != b"SQLite format 3\x00":
        r["defaut"] = "l'en-tête SQLite est absent ou abîmé"
    else:
        ps = int.from_bytes(h[16:18], "big")
        ps = 65536 if ps == 1 else ps
        pages = int.from_bytes(h[28:32], "big")
        if ps < 512 or ps & (ps - 1):
            r["defaut"] = "taille de page invalide (%d)" % ps
        elif pages and not r["wal"] and st.st_size < pages * ps:
            r["defaut"] = "fichier tronqué : %s pour %d pages de %d octets" % (_v19_octets(st.st_size), pages, ps)
    return r


def _quick_check(f, delai=V19_VERIF_BASE_MAX_S) -> str:
    """'ok', ou le premier défaut trouvé ; '' quand la base ne peut pas se vérifier d'ici (occupée, ouverte en lecture seule impossible, budget dépassé)."""
    try:
        c = sqlite3.connect(Path(f).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            t0 = time.monotonic()
            c.set_progress_handler(lambda: 1 if time.monotonic() - t0 > delai else 0, 100000)
            rows = c.execute("PRAGMA quick_check(5)").fetchall()
        finally:
            c.close()
    except sqlite3.OperationalError as e:
        m = str(e).lower()
        if any(x in m for x in ("interrupted", "locked", "busy", "unable to open", "readonly", "read-only")):
            return ""
        return "illisible : %s" % str(e)[:100]
    except sqlite3.DatabaseError as e:
        return "illisible : %s" % str(e)[:100]
    txt = "; ".join(str(r[0]) for r in rows)
    return "ok" if txt.strip() == "ok" else txt[:200]


def _integrite_travail(cibles):
    """Vérifie les bases une à une, la plus petite d'abord, dans un fil à part : une base de 450 Mo se parcourt en dizaines de secondes, et le relevé qui l'attendrait
    ferait perdre toutes les autres mesures de sa passe. Le résultat se dépose dans _V19_VERIF ; le prochain relevé le lit."""
    debut = time.monotonic()
    for _, f in sorted(cibles, key=lambda x: x[0]):
        if time.monotonic() - debut > V19_VERIF_TOTAL_S:
            break
        try:
            res = _quick_check(f)
        except Exception as e:
            res = "illisible : %s" % str(e)[:100]
        ancien = _V19_VERIF.get(str(f))
        _V19_VERIF[str(f)] = (time.time(), res if res else (ancien[1] if ancien else ""))


def _lancer_integrite(cibles):
    if not cibles:
        return
    with _V19_INTEGRITE["verrou"]:
        t = _V19_INTEGRITE["travail"]
        if t is not None and t.is_alive():
            return
        _V19_INTEGRITE["travail"] = threading.Thread(target=_integrite_travail, args=(list(cibles),), daemon=True, name="integrite-bases")
        _V19_INTEGRITE["travail"].start()


def _agreger_bases(motif_racines) -> dict:
    """Les bases des sociétés ou des utilisateurs, en un seul relevé : combien, quel poids, lesquelles ont un défaut d'en-tête."""
    n, total, defauts = 0, 0, []
    for f in motif_racines:
        try:
            r = _inspecter_base(f)
        except OSError:
            continue
        n += 1
        total += r["taille"] + r["wal"]
        if r["defaut"]:
            defauts.append("%s : %s" % (Path(f).name, r["defaut"]))
        if n >= 3000:
            break
    return {"n": n, "total": total, "defauts": defauts}


def collect_stores_v19() -> list:
    """Chaque base de Cassandra : poids, journal WAL, dernière écriture, état de l'en-tête et, de temps en temps, PRAGMA quick_check."""
    out = []
    bases = _bases_v19()
    total, dues = 0, []
    for cle, f in bases:
        try:
            r = _inspecter_base(f)
        except OSError as e:
            out.append(_mesure(cle, "application", "illisible : %s" % str(e)[:100], "warning"))
            continue
        total += r["taille"] + r["wal"]
        k = str(f)
        v = _V19_VERIF.get(k)
        if not r["defaut"] and r["taille"] <= V19_VERIF_MAX_OCTETS and (v is None or time.time() - v[0] >= V19_VERIF_BASE_S):
            dues.append((r["taille"], f))
        morceaux = [_v19_octets(r["taille"])]
        if r["wal"]:
            morceaux.append("WAL %s" % _v19_octets(r["wal"]))
        morceaux.append("écrite il y a %s" % _v19_age(time.time() - r["mtime"]))
        sev = "info"
        if r["defaut"]:
            morceaux.append(r["defaut"])
            sev = "warning"
        elif v and v[1] == "ok":
            morceaux.append("intégrité ok (vérifiée il y a %s)" % _v19_age(time.time() - v[0]))
        elif v and v[1]:
            morceaux.append("INTÉGRITÉ : %s" % v[1])
            sev = "warning"
        elif v is None:
            morceaux.append("première vérification d'intégrité en cours")
        else:
            morceaux.append("intégrité non vérifiable d'ici")
        if r["wal"] > 512 << 20 or (r["wal"] > 64 << 20 and r["wal"] > 4 * max(r["taille"], 1)):
            morceaux.append("journal WAL démesuré : les points de contrôle sont-ils bloqués ?")
            sev = "warning"
        out.append(_mesure(cle, "application", " · ".join(morceaux), sev))
    _lancer_integrite(dues)
    if bases:
        out.append(_mesure("store.total", "application", "%d bases · %s au total" % (len(bases), _v19_octets(total)), "info"))
    for cle, lib, motif in (("store.societes", "bases de sociétés", Path(RACINE_V19, "societes").rglob("*.db") if Path(RACINE_V19, "societes").is_dir() else []),
                            ("store.utilisateurs", "bases d'utilisateurs", Path(UTILISATEURS_V19).glob("*/data/cassandra/*/*.db") if Path(UTILISATEURS_V19).is_dir() else [])):
        a = _agreger_bases(motif)
        if a["n"]:
            out.append(_mesure(cle, "application", "%d %s · %s%s" % (a["n"], lib, _v19_octets(a["total"]), (" · " + " ; ".join(a["defauts"][:4])) if a["defauts"] else ""),
                               "warning" if a["defauts"] else "info"))
    return out


# ---------- le code en service ----------
def _code_scelle_travail(courant, release):
    """Lance outils/CN_bornes.py de la version en service (dans son processus : il lit les fichiers, n'en modifie aucun) et en tire {etat, fichiers, erreurs, ecarts}."""
    outil = os.path.join(courant, "outils", "CN_bornes.py")
    if not os.path.isfile(outil):
        res = {"etat": "absent"}
    else:
        rc, out, err = run_cmd_ex([sys.executable, outil, "--detail"], timeout=240, utf8=True)
        m = re.search(r"^TOTAL\s+(\d+)\s+(\d+)\s+(\d+)", out or "", re.M)
        if rc is None or not m:
            res = {"etat": "muet", "erreur": (err or out or "pas de réponse")[:120]}
        else:
            ecarts, courant_f = [], ""
            for ligne in out.splitlines():
                mf = re.match(r"^(\S.*?)  \[zone", ligne)
                if mf:
                    courant_f = mf.group(1)
                    continue
                me = re.match(r"^\s+ERREUR\s+(.*)$", ligne)
                if me:
                    ecarts.append((courant_f, me.group(1).strip()))
                    continue
                mi = re.match(r"^\s+info\s+(empreinte à recalculer.*)$", ligne)       # le corps d'une borne n'est plus celui qui a été scellé : l'outil ne le compte que comme « info »
                if mi:
                    ecarts.append((courant_f, mi.group(1).strip()))
            res = {"etat": "ok", "fichiers": int(m.group(1)), "erreurs": max(len(ecarts), int(m.group(3))), "ecarts": ecarts[:8]}
    with _V19_CODE["verrou"]:
        _V19_CODE["res"], _V19_CODE["t"], _V19_CODE["release"] = res, time.time(), release


def collect_code_v19() -> list:
    """Le code déployé est-il celui qui a été scellé ? Relevé en arrière-plan (des centaines de fichiers) ; ce passage rend le dernier résultat."""
    courant = os.path.realpath(os.path.join(RACINE_V19, "current"))
    if not os.path.isdir(courant):
        return []
    release = os.path.basename(courant)
    with _V19_CODE["verrou"]:
        du = (time.time() - _V19_CODE["t"] >= V19_CODE_PERIODE_S) or _V19_CODE["release"] != release
        deja = _V19_CODE.get("travail") is not None and _V19_CODE["travail"].is_alive()
        if du and not deja:
            _V19_CODE["travail"] = threading.Thread(target=_code_scelle_travail, args=(courant, release), daemon=True, name="code-scelle")
            _V19_CODE["travail"].start()
        res = _V19_CODE["res"]
    if res is None:
        return [_mesure("code.scelle", "application", "première vérification en cours (version %s)" % release, "info")]
    age = _v19_age(time.time() - _V19_CODE["t"])
    if res["etat"] == "absent":
        return [_mesure("code.scelle", "application", "les outils de scellé ne sont pas déployés avec la version %s : l'intégrité du code n'est pas vérifiable" % release, "info")]
    if res["etat"] == "muet":
        return [_mesure("code.scelle", "application", "la vérification du scellé n'a pas abouti : %s" % res.get("erreur", ""), "warning")]
    if res["erreurs"]:
        det = " ; ".join("%s : %s" % e for e in res["ecarts"][:5])
        return [_mesure("code.scelle", "application", "%d écart(s) au scellé sur %d fichiers (version %s, vérifié il y a %s) : %s" % (res["erreurs"], res["fichiers"], release, age, det), "warning")]
    return [_mesure("code.scelle", "application", "%d fichiers conformes au scellé (version %s, vérifié il y a %s)" % (res["fichiers"], release, age), "info")]


# ---------- le courtier racine ----------
def _racines_declarees() -> dict:
    """{module: {commandes déclarées}} lu dans les manifestes de la version en service ([[racine]])."""
    res = {}
    base = Path(RACINE_V19, "current", "modules")
    if not base.is_dir():
        return res
    try:
        import tomllib
    except ImportError:
        tomllib = None
    for m in sorted(base.glob("*/CN_manifeste.toml")):
        try:
            texte = m.read_text(encoding="utf-8")
            if "[[racine]]" not in texte:
                continue
            if tomllib:
                ids = {str(x.get("id")) for x in (tomllib.loads(texte).get("racine") or []) if x.get("id")}
            else:
                ids = set(re.findall(r"\[\[racine\]\][^\[]*?\bid\s*=\s*\"([^\"]+)\"", texte))
        except (OSError, ValueError):
            continue
        if ids:
            res[m.parent.name] = ids
    return res


def _sur_root(chemin, dossier) -> str:
    """'' si le chemin est à root et que personne d'autre ne peut l'écrire, sinon pourquoi pas."""
    try:
        st = os.lstat(chemin)
    except OSError:
        return "absent"
    import stat as _stat
    if _stat.S_ISLNK(st.st_mode):
        return "est un lien"
    if dossier and not _stat.S_ISDIR(st.st_mode):
        return "n'est pas un dossier"
    if not dossier and (not _stat.S_ISREG(st.st_mode) or not st.st_mode & 0o100):
        return "n'est pas un programme exécutable"
    if st.st_uid != 0:
        return "n'appartient pas à root (uid %d)" % st.st_uid
    if st.st_mode & 0o022:
        return "modifiable par un autre que root (mode %o)" % (st.st_mode & 0o7777)
    return ""


def collect_courtier_v19() -> list:
    """Le courtier root : ses unités, sa file de demandes, et surtout les commandes qu'il lance en root — chacune doit être déclarée, à root, non modifiable."""
    out = []
    p = _props_unite("cassandra-courtier.path", ("LoadState", "ActiveState"))
    s = _props_unite("cassandra-courtier.service", ("LoadState", "ActiveState", "Result"))
    libexec = Path(LIBEXEC_V19)
    if p.get("LoadState") != "loaded" and not libexec.is_dir():
        return [_mesure("courtier.etat", "application", "pas de courtier racine installé (aucune commande root à surveiller)", "info")]
    if p.get("LoadState") != "loaded":
        out.append(_mesure("courtier.etat", "application", "des commandes root existent dans %s mais le courtier n'est pas installé" % libexec, "warning"))
    else:
        etat_s = s.get("Result", "") if s.get("ActiveState") == "failed" else ""
        ok = p.get("ActiveState") in ("active", "waiting", "running") and s.get("ActiveState") != "failed"
        out.append(_mesure("courtier.etat", "application", "déclencheur %s · service %s%s" % (p.get("ActiveState", "?"), s.get("ActiveState", "?"), (" (" + etat_s + ")") if etat_s else ""),
                           "info" if ok else "warning"))
    # la file : des demandes qui attendent depuis longtemps = un courtier qui ne répond plus
    spool = Path(DONNEES_V19, "courtier")
    if spool.is_dir():
        try:
            att = [os.stat(spool / n).st_mtime for n in os.listdir(spool) if n.endswith(".json")]
            mode = os.stat(spool).st_mode & 0o777
            pb = []
            if att and time.time() - min(att) > 120:
                pb.append("la plus ancienne attend depuis %s" % _v19_age(time.time() - min(att)))
            if mode & 0o077:
                pb.append("le dossier des demandes est ouvert à d'autres que son propriétaire (mode %o)" % mode)
            out.append(_mesure("courtier.file", "application", "%d demande(s) en attente%s" % (len(att), (" · " + " ; ".join(pb)) if pb else ""), "warning" if pb else "info"))
        except OSError:
            pass
    # les commandes posées contre celles que les manifestes déclarent
    decl = _racines_declarees()
    anomalies, posees, modules = [], 0, 0
    if libexec.is_dir():
        r = _sur_root(libexec, True)
        if r:
            anomalies.append("%s %s" % (libexec, r))
        try:
            dossiers = sorted(x for x in os.listdir(libexec))
        except OSError:
            dossiers = []
        for mod in dossiers:
            d = libexec / mod
            if not d.is_dir():
                anomalies.append("%s : fichier inattendu" % d)
                continue
            modules += 1
            r = _sur_root(d, True)
            if r:
                anomalies.append("%s %s" % (d, r))
            attendues = decl.get(mod)
            try:
                presentes = sorted(os.listdir(d))
            except OSError:
                presentes = []
            for c in presentes:
                if (d / c).is_dir():
                    # un sous-dossier est la donnée du module (voix/voix = ses modèles de voix), pas une commande : il doit seulement rester à root et fermé
                    r = _sur_root(d / c, True)
                    if r:
                        anomalies.append("%s/%s %s" % (mod, c, r))
                    continue
                posees += 1
                if attendues is None or c not in attendues:
                    anomalies.append("%s/%s n'est déclarée par aucun manifeste" % (mod, c))
                r = _sur_root(d / c, False)
                if r:
                    anomalies.append("%s/%s %s" % (mod, c, r))
            for c in sorted((attendues or set()) - set(presentes)):
                anomalies.append("%s/%s est déclarée mais pas posée" % (mod, c))
        out.append(_mesure("courtier.commandes", "application", "%d commande(s) root pour %d module(s)%s" % (
            posees, modules, (" · " + " ; ".join(anomalies[:6]) + (" …" if len(anomalies) > 6 else "")) if anomalies else ", toutes déclarées, à root, non modifiables"),
            "warning" if anomalies else "info"))
    return out


# LE TÉMOIN EXTÉRIEUR : un petit script, posé sur une AUTRE machine, appelle l'adresse publique de Cassandra toutes les minutes avec cette signature. Le démon n'a donc qu'à lire
# ses journaux d'accès : quand le témoin s'est montré pour la dernière fois, et s'il s'est tu. Un témoin qu'on n'a jamais vu n'est pas une panne (il est facultatif).
TEMOIN_SIGNATURE = "cassandra-temoin"
TEMOIN_SILENCE_S = 15 * 60


def _temoin_vu_dans(lignes) -> tuple:
    """(instant UNIX, nom) de la dernière visite du témoin dans ces lignes de journal, ou (None, "")."""
    meilleur, nom = None, ""
    for l in lignes:
        i = l.find(TEMOIN_SIGNATURE)
        if i < 0:
            continue
        m = re.search(r"\[(\d\d/\w{3}/\d{4}:\d\d:\d\d:\d\d) ([+-]\d{4})\]", l)
        if not m:
            continue
        try:
            t = datetime.strptime(m.group(1) + " " + m.group(2), "%d/%b/%Y:%H:%M:%S %z").timestamp()
        except ValueError:
            continue
        if meilleur is None or t > meilleur:
            meilleur, nom = t, (re.match(r"cassandra-temoin/([\w.-]{1,40})", l[i:]) or [None, ""])[1]
    return meilleur, nom


def collect_temoin_v19() -> list:
    """Le témoin extérieur a-t-il appelé récemment ? Rien à dire tant qu'aucun n'a jamais appelé ; un témoin vu puis tu depuis 15 minutes est une alerte."""
    meilleur, nom = None, ""
    for chemin in set(_journaux_acces().values()):
        try:
            taille = os.path.getsize(chemin)
            with open(chemin, "rb") as f:
                f.seek(max(0, taille - 2 * 1048576))
                t, n = _temoin_vu_dans(f.read().decode("utf-8", "replace").splitlines())
        except OSError:
            continue
        if t is not None and (meilleur is None or t > meilleur):
            meilleur, nom = t, n
    conn = get_conn()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS world_meta (cle TEXT PRIMARY KEY, valeur TEXT)")
        if meilleur is not None:
            conn.execute("INSERT OR REPLACE INTO world_meta (cle, valeur) VALUES ('temoin:vu', ?)", ("%d|%s" % (meilleur, nom),))
            conn.commit()
        else:
            r = conn.execute("SELECT valeur FROM world_meta WHERE cle='temoin:vu'").fetchone()
            if r and "|" in r[0]:
                a, _, b = r[0].partition("|")
                meilleur, nom = (float(a) if a.isdigit() else None), b
    except Exception as e:
        print(f"[TEMOIN] {e}", file=sys.stderr)
    if meilleur is None:
        return [_mesure("temoin.exterieur", "application", "aucun témoin extérieur ne s'est encore signalé (facultatif : il prévient quand Cassandra ne répond plus du dehors)", "info")]
    age = time.time() - meilleur
    qui = (" (%s)" % nom) if nom else ""
    if age > TEMOIN_SILENCE_S:
        return [_mesure("temoin.exterieur", "application", "le témoin extérieur%s ne s'est pas montré depuis %s : est-il arrêté, ou Cassandra injoignable du dehors ?" % (qui, _v19_age(age)), "warning")]
    return [_mesure("temoin.exterieur", "application", "vu il y a %s%s" % (_v19_age(age), qui), "info")]


def collect_cassandra_v19() -> list:
    """Tout ce que le démon voit de Cassandra V19. Une panne d'un relevé se dit, elle n'efface pas les autres."""
    out = []
    if not _noyau_v19_present() and not os.path.isdir(RACINE_V19):
        return out                       # une machine sans Cassandra : rien à dire
    for fn in (collect_noyau_v19, collect_stores_v19, collect_code_v19, collect_courtier_v19, collect_temoin_v19):
        try:
            out.extend(fn() or [])
        except Exception as e:
            print(f"[V19] {fn.__name__} : {e}", file=sys.stderr)
            out.append(_mesure("noyau.releve_" + fn.__name__.replace("collect_", "").replace("_v19", ""), "application", "le relevé a échoué : %s" % str(e)[:150], "warning"))
    return out


def collect_sante_applicative() -> list:
    out = []
    # Trafic et erreurs par site : journaux FastPanel (un par site), puis ceux de nginx et d'apache
    journaux = _journaux_acces()
    for nom, chemin in sorted(journaux.items()):
        r = _trafic_heure(chemin)
        if not r or not r[0]:
            continue
        n, e4, e5, robots, e5_redem, eff, refus = r
        pct = 100.0 * e5 / n
        nr = sum(robots.values())
        tete = sorted(robots.items(), key=lambda kv: -kv[1])[:3]
        part = (" · %d %% de robots (%s)" % (round(100.0 * nr / n), ", ".join("%s %d %%" % (k, round(100.0 * v / n)) for k, v in tete))) if nr else ""
        redem = (" · %d autre%s pendant un redémarrage de Cassandra" % (e5_redem, "s" if e5_redem > 1 else "")) if e5_redem else ""
        effr = (" · %d tentative%s d'effraction" % (eff, "s" if eff > 1 else "")) if eff else ""
        if refus:
            effr += " · %d connexion%s refusée%s" % (refus, "s" if refus > 1 else "", "s" if refus > 1 else "")
        out.append(_mesure("trafic.%s" % nom, "trafic", "%d requêtes dans l'heure · %d erreurs 5xx (%.0f %%)%s · %d 4xx%s%s" % (
                               n, e5, pct, redem, e4, part, effr),
                           "warning" if (e5 >= 10 and pct >= 5) else "info"))
    # MySQL / MariaDB
    if _qui("mysqladmin"):
        st = run_cmd(["mysqladmin", "status"], timeout=10) or ""
        m = re.search(r"Threads:\s*(\d+).*?Slow queries:\s*(\d+).*?Queries per second avg:\s*([\d.]+)", st)
        if m:
            out.append(_mesure("mysql.etat", "application", "%s connexions · %s requêtes/s · %s requêtes lentes depuis le démarrage" % (
                               m.group(1), ("%.1f" % float(m.group(3))).replace(".", ","), m.group(2)),
                               "warning" if int(m.group(1)) >= 140 else "info"))
        elif st:
            out.append(_mesure("mysql.etat", "application", "injoignable : %s" % st.strip()[:120], "warning"))
    out.extend(collect_cassandra_v19())
    if _unite_noyau() in (None, "cassandra.service"):
        out.extend(_sante_cassandra_v18())
    return out


def _sante_cassandra_v18() -> list:
    """Cassandra V18 : ses modèles d'IA (2 dernières heures), sa mémoire, son processus (unité cassandra.service, cassandra_memory.db)."""
    out = []
    mem = os.path.join(os.path.dirname(DB_PATH), "cassandra_memory.db")
    if os.path.exists(mem):
        try:
            c = sqlite3.connect("file:%s?mode=ro" % mem, uri=True, timeout=5)
            try:
                depuis = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H")
                rows = c.execute("SELECT fonction, SUM(appels), MAX(p95_ms), SUM(erreurs) FROM function_metrics "
                                 "WHERE heure >= ? AND fonction LIKE 'modele.%' GROUP BY fonction", (depuis,)).fetchall()
            finally:
                c.close()
            for fonc, n, p95, err in rows:
                if not n:
                    continue
                out.append(_mesure("cassandra.%s" % fonc.replace(".", "_"), "application",
                                   "%d appels en 2 h · réponse en %.1f s (p95) · %d erreurs" % (n, (p95 or 0) / 1000.0, err or 0),
                                   "warning" if (err or 0) >= max(3, 0.2 * n) or (p95 or 0) >= 60000 else "info"))
        except Exception as e:
            print(f"[SANTE] métriques de Cassandra : {e}", file=sys.stderr)
        try:
            out.append(_mesure("cassandra.memoire", "application", "base mémoire : %.0f Mo" % (os.path.getsize(mem) / 1048576.0)))
        except Exception:
            pass
    if _qui("systemctl"):
        info = dict(x.split("=", 1) for x in (run_cmd(["systemctl", "show", "cassandra.service", "-p", "MemoryCurrent,NRestarts,ActiveEnterTimestamp"], timeout=5) or "").splitlines() if "=" in x)
        try:
            mo = int(info.get("MemoryCurrent", "0")) / 1048576.0
            if mo:
                out.append(_mesure("cassandra.processus", "application", "%.0f Mo de RAM · %s redémarrage(s) automatique(s) · démarrée %s" % (
                    mo, info.get("NRestarts", "0"), (info.get("ActiveEnterTimestamp") or "?")[:30]), "warning" if mo >= 4096 else "info"))
        except ValueError:
            pass
    return out


def _premieres_vues(espace: str, cles) -> dict:
    """{clé: date de première vue}. À la toute première prise de connaissance d'un espace, tout ce qui existe
    est « connu » (0000) : seul ce qui apparaît ENSUITE est nouveau."""
    k = get_conn()
    try:
        k.execute("CREATE TABLE IF NOT EXISTS world_meta (cle TEXT PRIMARY KEY, valeur TEXT)")
        vues = {r[0][len(espace) + 1:]: r[1] for r in k.execute("SELECT cle, valeur FROM world_meta WHERE cle LIKE ?", (espace + ":%",))}
        premiere = not vues
        maint = datetime.now().isoformat()
        for c in cles:
            if c not in vues:
                vues[c] = "0000" if premiere else maint
                k.execute("INSERT OR REPLACE INTO world_meta (cle, valeur) VALUES (?,?)", (espace + ":" + c, vues[c]))
        k.commit()
        return vues
    finally:
        k.close()


def _depuis_24h(vu: str) -> bool:
    return vu > (datetime.now() - timedelta(hours=24)).isoformat()


def collect_fail2ban_prisons() -> list:
    """Chaque prison fail2ban : bannies maintenant, bannies depuis son démarrage, échecs en cours. « Aucune
    adresse bannie » au total ne disait pas si les prisons travaillaient."""
    if not _qui("fail2ban-client"):
        return []
    st = run_cmd(["fail2ban-client", "status"], timeout=10) or ""
    m = re.search(r"Jail list:\s*(.+)", st)
    out = []
    for j in [x.strip() for x in (m.group(1).split(",") if m else []) if x.strip()]:
        t = run_cmd(["fail2ban-client", "status", j], timeout=10) or ""
        g = lambda e: int((re.search(e + r":\s*(\d+)", t) or [0, 0])[1])
        out.append(_mesure("prison.%s" % j, "securite", "%d bannie%s maintenant · %d depuis le démarrage de fail2ban · %d échec%s en cours" % (
            g("Currently banned"), "s" if g("Currently banned") > 1 else "", g("Total banned"),
            g("Currently failed"), "s" if g("Currently failed") > 1 else "")))
    return out


_DNS_LOCAL_CONF = os.environ.get("SENSORIUM_DNS_LOCAL_CONF") or "/etc/cassandra/dns-local.conf"
_DNS_LOCAL_NOMS = os.environ.get("SENSORIUM_DNS_LOCAL_NOMS") or "/var/lib/cassandra-dns-local/noms.hosts"


def collect_dns_local() -> list:
    """LE DNS LOCAL DE LA MAISON (10-10) : les sites d'ici doivent s'y résoudre vers l'adresse locale. Tombé, la
    maison retombe sur la box : les sites la voient de nouveau venir de la box, et si la box le donne seul aux
    appareils, plus rien ne se résout. Chaque adresse d'écoute est interrogée."""
    if not os.path.exists(_DNS_LOCAL_CONF) or not _qui("dig"):
        return []
    try:
        with open(_DNS_LOCAL_CONF, encoding="utf-8") as _f:
            ecoutes = re.findall(r"(?m)^listen-address=(\S+)", _f.read())
        with open(_DNS_LOCAL_NOMS, encoding="utf-8") as _f:
            noms = [l.split()[1] for l in _f if l.strip() and not l.startswith("#")]
    except Exception:
        ecoutes, noms = [], []
    if not noms:
        return [_mesure("dns_local", "reseau", "AUCUN NOM : la liste des sites est vide", sev="warning")]
    attendu = next((a for a in ecoutes if ":" not in a), "")
    ko = []
    for a in ecoutes:
        r = (run_cmd(["dig", "+short", "+time=2", "+tries=1", "A", noms[0], "@" + a], timeout=6) or "").split()
        if attendu not in r:
            ko.append("%s ne répond pas juste (%s)" % (a, " ".join(r) or "rien"))
    if ko:
        return [_mesure("dns_local", "reseau", "EN PANNE · " + " ; ".join(ko), sev="warning")]
    return [_mesure("dns_local", "reseau", "%d site%s résolu%s vers %s · %s" % (
        len(noms), "s" if len(noms) > 1 else "", "s" if len(noms) > 1 else "", attendu, " et ".join(ecoutes)))]


# ── L'HORLOGE ET LA RÉSOLUTION DNS (docs/CN_SENSORIUM_EVOLUTION.md §10) ──────────────────────────────────────────────────────────────────────────────
# Une machine sans horloge matérielle (Raspberry Pi sans pile) repart d'une date fausse tant que le réseau n'a pas répondu ; un DNS d'opérateur qui « filtre » répond 127.0.0.1
# ou 0.0.0.0 à la place de la vraie adresse. Ni l'un ni l'autre ne se voit sans mesure. Rien ici n'écrit : on lit ce que chrony et dig disent, et on le compare.
_RESOLV_CONF = os.environ.get("SENSORIUM_RESOLV_CONF") or "/etc/resolv.conf"
_RTC_DIR = os.environ.get("SENSORIUM_RTC_DIR") or "/sys/class/rtc"
_DNS_NOMS = tuple((os.environ.get("SENSORIUM_DNS_NOMS") or "iana.org example.com").split())[:2]
_DNS_PUBLICS = ("1.1.1.1", "9.9.9.9")
_IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_HORLOGE_MIN = 1735689600                    # 2025-01-01 UTC : avant, l'heure de la machine n'a jamais été réglée


def _chrony_ecart(texte: str):
    """(écart en secondes — positif : la machine est EN AVANCE —, synchronisée ?) d'après `chronyc tracking`, ou (None, None) si le texte n'est pas lisible."""
    m = re.search(r"(?m)^System time\s*:\s*([0-9.eE+-]+) seconds (fast|slow) of NTP time", texte or "")
    sync = re.search(r"(?m)^Leap status\s*:\s*(.+)$", texte or "")
    if not m:
        return None, None
    ecart = float(m.group(1)) * (1 if m.group(2) == "fast" else -1)
    return ecart, bool(sync) and sync.group(1).strip().lower() == "normal"


def collect_horloge() -> list:
    """Synchronisation et dérive de l'horloge (chrony), présence d'une horloge matérielle. Sans chrony ni timedatectl : rien, jamais un « ok » inventé."""
    rows = []
    maintenant = time.time()
    td = run_cmd(["timedatectl", "show", "-p", "NTPSynchronized"], timeout=5) if _qui("timedatectl") else ""
    ntp = "yes" in td.lower() if td else None
    ecart, sync = _chrony_ecart(run_cmd(["chronyc", "tracking"], timeout=8)) if _qui("chronyc") else (None, None)
    if maintenant < _HORLOGE_MIN:
        rows.append(_mesure("horloge.synchronisation", "horloge", "HORLOGE NON RÉGLÉE : la machine croit être en %d" % datetime.fromtimestamp(maintenant, timezone.utc).year, sev="warning"))
    elif ecart is not None:
        if not sync:
            rows.append(_mesure("horloge.synchronisation", "horloge", "NON SYNCHRONISÉE (chrony) · écart estimé %+.3f s" % ecart, sev="warning"))
        elif abs(ecart) > 0.5:
            rows.append(_mesure("horloge.synchronisation", "horloge", "DÉRIVE de %+.3f s par rapport au temps réseau (chrony)" % ecart, sev="warning"))
        else:
            rows.append(_mesure("horloge.synchronisation", "horloge", "synchronisée · écart %+.3f s (chrony)" % ecart))
    elif ntp is not None:
        rows.append(_mesure("horloge.synchronisation", "horloge", "synchronisée (NTP)" if ntp else "NON SYNCHRONISÉE (NTP)", sev="info" if ntp else "warning"))
    if os.path.isdir(_RTC_DIR):
        if not any(n.startswith("rtc") for n in os.listdir(_RTC_DIR)):
            rows.append(_mesure("horloge.materielle", "horloge", "aucune horloge matérielle : l'heure d'après un redémarrage dépend du réseau", sev="warning" if ntp is False else "info"))
    return rows


def _dns_adresses(nom: str, serveur: str):
    """(adresses IPv4 reçues, durée en ms) d'une question à UN serveur ; ([], ms) s'il n'a rien répondu."""
    t0 = time.perf_counter()
    sortie = run_cmd(["dig", "+short", "+time=2", "+tries=1", "A", nom, "@" + serveur], timeout=6) or ""
    return [a for a in sortie.split() if _IPV4.match(a)], int((time.perf_counter() - t0) * 1000)


def _dns_puits(adresses) -> bool:
    """Une réponse « puits » : uniquement 127.x ou 0.0.0.0 (un filtre, un DNS d'opérateur qui détourne, un résolveur local qui refuse)."""
    return bool(adresses) and all(a.startswith("127.") or a == "0.0.0.0" for a in adresses)


def collect_dns_sante() -> list:
    """La résolution vue de cette machine : le résolveur configuré répond-il, vite, et juste ? Sa réponse est comparée à celle d'un résolveur public QUAND elle est vide ou « puits ».
    Une différence d'adresses seule n'est pas une panne (les réseaux de diffusion répondent selon le lieu). Le serve-stale d'un résolveur ne se mesure pas d'ici."""
    if not _qui("dig"):
        return []
    try:
        with open(_RESOLV_CONF, encoding="utf-8") as f:
            locaux = re.findall(r"(?m)^nameserver\s+(\S+)", f.read())[:1]
    except Exception:
        locaux = []
    locaux = [a for a in locaux if _IPV4.match(a)]
    if not locaux or not _DNS_NOMS:
        return []
    srv, ms_max, pb = locaux[0], 0, []
    for nom in _DNS_NOMS:
        loc, ms = _dns_adresses(nom, srv)
        ms_max = max(ms_max, ms)
        if loc and not _dns_puits(loc):
            continue
        pub = []
        for p in _DNS_PUBLICS:
            pub, _ = _dns_adresses(nom, p)
            if pub:
                break
        if not pub:
            pb.append(("aucun résolveur ne répond pour %s : Internet est peut-être coupé" % nom, "info"))
        elif not loc:
            pb.append(("le résolveur %s ne répond pas pour %s (le public répond %s)" % (srv, nom, pub[0]), "warning"))
        else:
            pb.append(("PUITS : le résolveur %s répond %s pour %s alors que le public répond %s (DNS d'opérateur ou filtre)" % (srv, loc[0], nom, pub[0]), "warning"))
    if any(sev == "warning" for _, sev in pb):
        return [_mesure("dns.sante", "dns", " ; ".join(t for t, _ in pb), sev="warning")]
    if pb:
        return [_mesure("dns.sante", "dns", pb[0][0], sev="info")]
    return [_mesure("dns.sante", "dns", "le résolveur %s répond juste (%d ms)" % (srv, ms_max), sev="warning" if ms_max > 1500 else "info")]


def collect_outils_securite() -> list:
    """LES OUTILS DE SÉCURITÉ (10-10) — Lynis, Trivy, ClamAV, CrowdSec, s'ils sont installés : ce qu'ils ont
    trouvé à leur dernier passage (<données>/securite/<outil>.json, écrit par tools/cassandra_securite_outils.py).
    Un outil absent n'a pas de mesure ; un résultat trop vieux dit que l'outil ne repasse plus."""
    dossier = os.path.join(os.environ.get("CASSANDRA_DATA_DIR") or "/var/lib/cassandra", "securite")
    out = []
    bin_de = {"lynis": "lynis", "trivy": "trivy", "clamav": "clamscan", "crowdsec": "cscli"}
    vieux_de = {"lynis": 10, "trivy": 10, "clamav": 10, "crowdsec": 1}       # jours : une semaine de marge
    for o, b in bin_de.items():
        if not _qui(b):
            continue
        cle = "outil_secu." + o
        try:
            with open(os.path.join(dossier, o + ".json"), encoding="utf-8") as f:
                r = json.load(f)
        except Exception:
            out.append(_mesure(cle, "securite", "installé · premier passage à venir"))
            continue
        try:
            age = (datetime.now() - datetime.strptime(r.get("quand", ""), "%Y-%m-%d %H:%M:%S")).days
        except ValueError:
            age = 0
        sev, val = "info", ""
        if o == "lynis":
            av = r.get("avertissements") or []
            # LE CHIFFRE QUI COMPTE EN TÊTE : une alerte acceptée revient si le PREMIER nombre du texte monte
            # (_sensorium_nombre). En tête, le score (plus haut = mieux) ferait l'inverse ; les avertissements, non.
            val = "%d avertissement%s · score %s/100 · %d conseil%s" % (len(av), "s" if len(av) > 1 else "", r.get("score"),
                                                                       r.get("suggestions_n", 0), "s" if r.get("suggestions_n", 0) > 1 else "")
            if av:
                sev, val = "warning", val + " : " + " ; ".join(a.get("texte", "")[:80] for a in av[:3])
        elif o == "trivy":
            I = [i for i in r.get("images") or [] if not i.get("erreur")]
            crit = sum(i.get("critiques", 0) for i in I)
            corr = sum(i.get("corrigeables", 0) for i in I)
            pires = sorted(I, key=lambda i: -i.get("critiques", 0))[:3]
            # Les critiques en tête (et non le nombre d'images) : acceptée, l'alerte revient si elles augmentent.
            val = "%d faille%s critique%s · %d image%s · %d corrigée%s en amont, en attente d'une nouvelle image" % (
                crit, "s" if crit > 1 else "", "s" if crit > 1 else "", len(I), "s" if len(I) > 1 else "", corr, "s" if corr > 1 else "")
            if crit:
                sev, val = "warning", val + " : " + ", ".join("%s (%d)" % (i["image"], i["critiques"]) for i in pires if i.get("critiques"))
        elif o == "clamav":
            inf = r.get("infectes") or []
            if inf:
                sev, val = "critical", "%d FICHIER%s INFECTÉ%s : %s" % (len(inf), "S" if len(inf) > 1 else "", "S" if len(inf) > 1 else "",
                                                                     " ; ".join("%s (%s)" % (x["fichier"], x["menace"]) for x in inf[:3]))
            else:
                val = "%s · aucune menace · signatures du %s" % (
                    ("%d fichiers analysés" % r["analyses"]) if r.get("analyses") is not None else "balayage complet",
                    r.get("signatures") or "?")
                try:
                    if (datetime.now() - datetime.strptime(r.get("signatures") or "", "%Y-%m-%d %H:%M")).days > 3:
                        sev, val = "warning", val + " (PÉRIMÉES : freshclam ne les met plus à jour)"
                except ValueError:
                    pass
        elif o == "crowdsec":
            if not (r.get("moteur") and r.get("videur")):
                sev = "warning"
                val = "moteur %s · videur %s" % ("actif" if r.get("moteur") else "ARRÊTÉ", "actif" if r.get("videur") else "ARRÊTÉ")
            else:
                val = "%d bannie%s ici · %d dans la liste communautaire · %d alerte%s en 24 h" % (
                    r.get("decisions_locales", 0), "s" if r.get("decisions_locales", 0) > 1 else "", r.get("liste_communautaire", 0),
                    r.get("alertes_24h", 0), "s" if r.get("alertes_24h", 0) > 1 else "")
        if age > vieux_de[o]:
            sev, val = ("warning" if sev == "info" else sev), val + " — dernier passage il y a %d jours : il ne repasse plus" % age
        out.append(_mesure(cle, "securite", val, sev))
    return out


_DOMAINES_CACHE = {"t": 0, "d": []}
_DKIM_SELECTEURS = ("default", "dkim", "mail", "selector1", "selector2", "google", "k1", "s1", "s2",
                    "ovhmo-selector-1", "ovhmo-selector-2", "ovhex", "fm1", "mxvault")


def collect_courriel_domaines() -> list:
    """QUI PEUT ENVOYER AU NOM DE MES DOMAINES (10-10) : SPF, DKIM, DMARC de chaque domaine servi ici. Sans eux,
    n'importe qui envoie « de » chez vous, et vos vrais envois finissent en indésirables. Relu toutes les heures."""
    if time.time() - _DOMAINES_CACHE["t"] < 3600 and _DOMAINES_CACHE["d"]:
        return _DOMAINES_CACHE["d"]
    if not _qui("dig"):
        return []
    try:
        k = get_conn()
        noms = {r[0] for r in k.execute("SELECT DISTINCT domain FROM web_sites")}
        k.close()
    except Exception:
        noms = set()
    racines = _sys_formes("racines_de_domaines", noms=sorted(noms, key=str))

    def txt(nom):
        return [l.strip().strip('"').replace('" "', "") for l in (run_cmd(["dig", "+short", "+time=3", "+tries=1", "TXT", nom], timeout=8) or "").splitlines() if l.strip()]
    ip = ""
    try:
        ip = _ip_publique() or ""
    except Exception:
        pass
    out = []
    for d in racines:
        texte, sev = _sys_formes("courriel_domaine", txt_domaine=txt(d), txt_dmarc=txt("_dmarc." + d),
                                 dkim=[[sel, txt("%s._domainkey.%s" % (sel, d))] for sel in _DKIM_SELECTEURS], ip=ip)
        out.append(_mesure("domaine_courriel.%s" % d, "courriel", texte, sev))
    _DOMAINES_CACHE.update({"t": time.time(), "d": out})
    return out


def collect_images_docker() -> list:
    """L'âge de l'image de chaque conteneur : les correctifs de sécurité d'un service arrivent par elle."""
    if not _qui("docker"):
        return []
    out = []
    for l in (run_cmd(["docker", "ps", "--format", "{{.Names}}|{{.Image}}"], timeout=10) or "").splitlines():
        nom, _, img = l.partition("|")
        cree = (run_cmd(["docker", "image", "inspect", "-f", "{{.Created}}", img], timeout=10) or "").strip()[:19]
        try:
            age = (datetime.now(timezone.utc) - datetime.strptime(cree, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)).days
        except Exception:
            continue
        out.append(_mesure("image.%s" % nom, "conteneur", "image %s construite il y a %d j%s" % (
            img, age, " : sans doute des correctifs en retard, à mettre à jour" if age > 60 else ""), "warning" if age > 60 else "info"))
    return out


def collect_tailnet() -> list:
    """LE TAILNET (09-10) : Tailscale passe tout le pare-feu — un appareil qui le rejoint entre partout. Un
    appareil NOUVEAU alerte 24 h ; un partage (serve) ou une publication sur Internet (Funnel) se dit."""
    if not _qui("tailscale"):
        return []
    out = []
    try:
        d = run_json(["tailscale", "status", "--json"], {}, timeout=10)
    except Exception:
        d = {}
    pairs = list((d.get("Peer") or {}).values())
    if pairs:
        noms = {}
        for p in pairs:
            nom = (p.get("DNSName") or "").split(".")[0] or p.get("HostName") or "?"
            noms[nom] = p
        vues = _premieres_vues("tailnet", noms.keys())
        for nom, p in sorted(noms.items()):
            if _depuis_24h(vues.get(nom, "0000")):
                out.append(_mesure("tailnet.nouveau.%s" % nom, "securite",
                                   "NOUVEL appareil dans le tailnet : %s (%s, %s) — vu la première fois le %s" % (
                                       nom, p.get("OS") or "?", (p.get("TailscaleIPs") or ["?"])[0], vues[nom][:16].replace("T", " ")),
                                   "warning"))
        out.append(_mesure("tailnet.appareils", "securite", "%d appareil%s : %s" % (
            len(noms), "s" if len(noms) > 1 else "", ", ".join(sorted(noms)))))
    # Partage et Funnel : `serve status --json` rend {} quand rien n'est partagé.
    try:
        sv = run_json(["tailscale", "serve", "status", "--json"], {}, timeout=10) or {}
    except Exception:
        sv = None
    if sv is not None:
        funnel = [h for h, v in (sv.get("AllowFunnel") or {}).items() if v]
        web = list((sv.get("Web") or {}).keys())
        if funnel:
            out.append(_mesure("tailnet.partage", "securite", "FUNNEL OUVERT : %s est publié sur Internet par Tailscale, à côté de la box et du pare-feu" % ", ".join(funnel), "warning"))
        elif web or sv.get("TCP"):
            out.append(_mesure("tailnet.partage", "securite", "partage dans le tailnet seulement : %s" % ", ".join(web or ["ports TCP"])))
        else:
            out.append(_mesure("tailnet.partage", "securite", "aucun partage ni Funnel"))
    return out


_BOX_JETON = os.environ.get("CASSANDRA_FREEBOX_TOKEN") or os.path.join(os.path.dirname(CASSANDRA_CONFIG), "freebox-app.token")


def _box_duree(sec) -> str:
    try:
        sec = int(sec)
    except Exception:
        return "?"
    j, r = divmod(sec, 86400)
    return ("%d j %d h" % (j, r // 3600)) if j else ("%d h %d min" % (r // 3600, (r % 3600) // 60))


def collect_box() -> list:
    """LA BOX (09-10) : ce qu'elle ouvre sur Internet, lu en LECTURE SEULE par son API locale. Sans jeton
    d'application autorisé sur la box, rien : la famille n'existe pas."""
    if not os.path.exists(_BOX_JETON):
        return []
    import hmac, urllib.request, urllib.error
    try:
        with open(_BOX_JETON, encoding="utf-8") as _f:
            c = json.load(_f)
        base = c["box"].rstrip("/") + c["base"]
    except Exception as e:
        return [_mesure("box.acces", "box", "jeton de la box illisible : %s" % str(e)[:120], "warning")]

    def api(chemin, corps=None, session=""):
        h = {"Content-Type": "application/json"}
        if session:
            h["X-Fbx-App-Auth"] = session
        req = urllib.request.Request(base + chemin, data=json.dumps(corps).encode() if corps is not None else None, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:
            try:
                d = json.load(e)
            except Exception:
                d = {"success": False, "error_code": "http_%d" % e.code}
        return d.get("result") if d.get("success") else None

    try:
        defi = (api("/login/") or {}).get("challenge")
        s = api("/login/session/", {"app_id": c["app_id"], "password": hmac.new(c["app_token"].encode(), str(defi).encode(), hashlib.sha1).hexdigest()})
        S = (s or {}).get("session_token")
    except Exception as e:
        return [_mesure("box.acces", "box", "API de la box injoignable : %s" % str(e)[:120], "warning")]
    if not S:
        return [_mesure("box.acces", "box", "la box refuse la session (application retirée de Freebox OS ?)", "warning")]
    out = []
    try:
        cx = api("/connection/", session=S) or {}
        up = cx.get("state") == "up"
        out.append(_mesure("box.connexion", "box", "%s · IPv4 %s%s · débit max ↓ %s ↑ %s Mb/s" % (
            "en ligne" if up else "HORS LIGNE (%s)" % cx.get("state"), cx.get("ipv4") or "?",
            (" · IPv6 %s" % cx.get("ipv6")) if cx.get("ipv6") else "",
            int((cx.get("bandwidth_down") or 0) / 1e6), int((cx.get("bandwidth_up") or 0) / 1e6)), "info" if up else "warning"))
        sy = api("/system/", session=S) or {}
        temp = [x.get("value") for x in (sy.get("sensors") or []) if isinstance(x.get("value"), (int, float))]
        out.append(_mesure("box.systeme", "box", "%s · micrologiciel %s · allumée depuis %s%s" % (
            sy.get("model_info", {}).get("pretty_name") or sy.get("board_name") or "Freebox", sy.get("firmware_version") or "?",
            _box_duree(sy.get("uptime_val")), (" · %d °C au plus chaud" % max(temp)) if temp else "")))
        cf = api("/connection/config/", session=S) or {}
        out.append(_mesure("box.acces_distant", "box", ("OUVERT : Freebox OS joignable depuis Internet (port %s)" % cf.get("remote_access_port"))
                           if cf.get("remote_access") else "fermé (Freebox OS n'est joignable que de la maison)",
                           "warning" if cf.get("remote_access") else "info"))
        v6 = api("/connection/ipv6/config/", session=S) or {}
        if v6.get("ipv6_enabled"):
            out.append(_mesure("box.ipv6", "box", "pare-feu IPv6 de la box actif" if v6.get("ipv6_firewall")
                               else "pare-feu IPv6 de la box COUPÉ : chaque appareil est joignable d'Internet en IPv6",
                               "info" if v6.get("ipv6_firewall") else "warning"))
        up_ = api("/upnpigd/config/", session=S) or {}
        up_r = api("/upnpigd/redir/", session=S) or []
        out.append(_mesure("box.upnp", "box", ("ACTIVÉ : les appareils peuvent ouvrir des ports seuls (%d ouverts)" % len(up_r))
                           if up_.get("enabled") else "désactivé (aucun appareil n'ouvre de port seul)",
                           "warning" if up_.get("enabled") else "info"))
        dmz = api("/fw/dmz/", session=S) or {}
        out.append(_mesure("box.dmz", "box", ("ACTIVE : %s reçoit tout ce qui n'est pas redirigé" % dmz.get("ip")) if dmz.get("enabled") else "désactivée",
                           "warning" if dmz.get("enabled") else "info"))
        ftp = api("/ftp/config/", session=S) or {}
        ftp_ouvert = ftp.get("enabled") and ftp.get("allow_remote_access")
        out.append(_mesure("box.ftp", "box", "FTP de la box OUVERT à Internet%s" % (" (anonyme !)" if ftp.get("allow_anonymous") else "")
                           if ftp_ouvert else ("actif, de la maison seulement" if ftp.get("enabled") else "éteint"),
                           "warning" if ftp_ouvert else "info"))
        vpn = [v.get("name") for v in (api("/vpn/", session=S) or []) if v.get("state") == "started"]
        out.append(_mesure("box.vpn", "box", ("serveur%s VPN démarré%s : %s" % ("s" if len(vpn) > 1 else "", "s" if len(vpn) > 1 else "", ", ".join(vpn)))
                           if vpn else "aucun serveur VPN démarré"))
        # Les redirections : une ligne chacune ; une NOUVELLE (moins de 24 h, hors première prise de connaissance) alerte.
        redir_brut = api("/fw/redir/", session=S)
        redir_lues = isinstance(redir_brut, list)        # la box a répondu (une liste vide est une vraie absence de redirection)
        redir = [r for r in (redir_brut if redir_lues else []) if r.get("enabled")]
        vues = {}
        try:
            k = get_conn()
            k.execute("CREATE TABLE IF NOT EXISTS world_meta (cle TEXT PRIMARY KEY, valeur TEXT)")
            vues = {r[0][len("box_redir:"):]: r[1] for r in k.execute("SELECT cle, valeur FROM world_meta WHERE cle LIKE 'box_redir:%'")}
            deja = k.execute("SELECT 1 FROM world_meta WHERE cle='box_redir_init'").fetchone()
            premiere = not vues and not deja             # la toute première prise de connaissance seulement
            maint = datetime.now().isoformat()
            lim = (datetime.now() - timedelta(hours=24)).isoformat()
            presentes = set()
            for r in redir:
                wan = r.get("wan_port_start")
                fin_ = r.get("wan_port_end")
                cle = "%s_%s" % (r.get("ip_proto"), wan if wan == fin_ else "%s-%s" % (wan, fin_))
                presentes.add(cle)
                if cle not in vues:
                    vues[cle] = "0000" if premiere else maint
                    k.execute("INSERT OR REPLACE INTO world_meta (cle, valeur) VALUES (?,?)", ("box_redir:" + cle, vues[cle]))
                nouvelle = vues[cle] > lim
                out.append(_mesure("box.redirection.%s" % cle, "box", "%s%s %s → %s:%s%s%s" % (
                    "NOUVELLE · " if nouvelle else "", r.get("ip_proto"), cle.split("_", 1)[1], r.get("lan_ip"), r.get("lan_port"),
                    (" (%s)" % (r.get("comment") or r.get("hostname"))) if (r.get("comment") or r.get("hostname")) else "",
                    (" · seulement depuis %s" % r.get("src_ip")) if r.get("src_ip") not in (None, "", "0.0.0.0") else " · depuis tout Internet"),
                    "warning" if nouvelle else "info"))
            if redir_lues:
                # Une redirection DISPARUE est oubliée : sa réouverture, des semaines plus tard (un logiciel via UPnP), alerte de nouveau.
                # Avant, une redirection connue le restait pour toujours et sa réouverture passait en silence.
                for cle in set(vues) - presentes:
                    k.execute("DELETE FROM world_meta WHERE cle=?", ("box_redir:" + cle,))
                k.execute("INSERT OR REPLACE INTO world_meta (cle, valeur) VALUES ('box_redir_init', ?)", (maint,))
            k.commit()
            k.close()
        except Exception as e:
            print(f"[BOX] redirections : {e}", file=sys.stderr)
        # LE WI-FI (10-10) : le chiffrement de chaque réseau ; ouvert, WEP ou WPA1 est une alerte.
        bss = api("/wifi/bss/", session=S)
        if isinstance(bss, list):
            noms_ch = {"wpa23_psk_ccmp": "WPA2/WPA3", "wpa3_psk_ccmp": "WPA3", "wpa2_psk_ccmp": "WPA2", "wpa2_psk_auto": "WPA2",
                       "wpa12_psk_auto": "WPA1/WPA2", "wpa_psk_tkip": "WPA1", "wep": "WEP", "none": "OUVERT"}
            vus_ssid, faibles = {}, []
            for b in bss:
                cfg = b.get("config") or {}
                if not cfg.get("enabled"):
                    continue
                ch = noms_ch.get(cfg.get("encryption"), cfg.get("encryption") or "?")
                vus_ssid.setdefault(cfg.get("ssid") or "?", set()).add(ch)
                if ch in ("OUVERT", "WEP", "WPA1", "WPA1/WPA2"):
                    faibles.append(cfg.get("ssid") or "?")
            wps = (api("/wifi/wps/config/", session=S) or {}).get("enabled")
            out.append(_mesure("box.wifi", "box", "%s · WPS %s" % (
                " · ".join("%s (%s)" % (s, "/".join(sorted(c))) for s, c in sorted(vus_ssid.items())),
                "actif (bouton de la box)" if wps else "désactivé") + ((" · CHIFFREMENT FAIBLE : %s" % ", ".join(faibles)) if faibles else ""),
                "warning" if faibles else "info"))
        # LES APPAREILS DE LA MAISON (09-10) : un appareil jamais vu sur le réseau alerte 24 h.
        hotes = api("/lan/browser/pub/", session=S)
        if isinstance(hotes, list):
            par_mac = {}
            for h in hotes:
                mac = str(((h.get("l2ident") or {}).get("id")) or "").lower()
                if mac:
                    par_mac[mac] = h
            vues_ = _premieres_vues("box_appareil", par_mac.keys())
            actifs = 0
            for mac, h in sorted(par_mac.items()):
                actifs += 1 if h.get("active") else 0
                if _depuis_24h(vues_.get(mac, "0000")):
                    ip = next((x.get("addr") for x in (h.get("l3connectivities") or []) if x.get("af") == "ipv4"), "?")
                    out.append(_mesure("box.appareil.%s" % mac.replace(":", ""), "box",
                                       "NOUVEL appareil sur le réseau : %s%s · %s · %s — vu la première fois le %s" % (
                                           h.get("primary_name") or "sans nom", (" (%s)" % h["vendor_name"]) if h.get("vendor_name") else "",
                                           ip, mac, vues_[mac][:16].replace("T", " ")), "warning"))
            out.append(_mesure("box.appareils", "box", "%d connecté%s sur %d connu%s" % (
                actifs, "s" if actifs > 1 else "", len(par_mac), "s" if len(par_mac) > 1 else "")))
        out.append(_mesure("box.redirections", "box", ("%d ouverte%s : %s" % (len(redir), "s" if len(redir) > 1 else "", " · ".join(
            "%s %s → %s" % (r.get("ip_proto"), r.get("wan_port_start"), r.get("comment") or r.get("hostname") or r.get("lan_ip")) for r in redir)))
                           if redir else ("aucune : rien n'entre de dehors" if redir_lues
                                          else "non lues cette fois : la box n'a pas répondu")))
    finally:
        try:
            api("/login/logout/", {}, session=S)
        except Exception:
            pass
    return out


# Les préfixes de mesures_diverses que le modèle du monde relit : une clé d'un autre préfixe est relevée, stockée, et jamais montrée (Argos, 03-11 : noyau., store., code. et courtier. manquaient).
PREFIXES_DIVERSES = ("courriel.", "ssh.", "conteneur_ressources.", "certbot.", "journaux.", "trafic.", "mysql.", "cassandra.", "box.", "tailnet.", "prison.", "domaine_courriel.", "image.", "dns_local",
                     "outil_secu.", "noyau.", "store.", "code.", "courtier.", "temoin.", "dns.", "horloge.")


def collect_mesures_diverses() -> list:
    rows = []
    # L'historique des attaques tourne à côté : son premier passage relit des jours d'archives (minutes).
    if not _SECU_VERROU.locked():
        threading.Thread(target=collect_securite_historique, daemon=True, name="secu-historique").start()
    for fn in (collect_file_courriel, collect_ssh_echecs, collect_docker_ressources, collect_certbot, collect_journaux_poids,
               collect_sante_applicative, collect_box, collect_tailnet, collect_fail2ban_prisons,
               collect_courriel_domaines, collect_images_docker, collect_dns_local, collect_horloge, collect_dns_sante, collect_outils_securite):
        try:
            rows.extend(fn() or [])
        except Exception as e:
            print(f"[MESURES] {fn.__name__} : {e}", file=sys.stderr)
    return rows


# PERF[O3]: save_many() — INSERT ligne par ligne → executemany() en batch.
# Avant : N appels conn.execute() individuels dans une boucle for.
# Après : 1 appel conn.executemany() avec toutes les valeurs d'un coup.
# Gain  : O(n) appels Python → O(1) appel SQLite.
#         Sur 1000 lignes : ~100ms → ~5ms (×20 typiquement).
# Bonus : suppression de BEGIN EXCLUSIVE → WAL permet les lectures concurrentes
#         pendant l'écriture (le socket server n'est plus bloqué).
# LES RELEVÉS D'ÉTAT INSTANTANÉ, où « vide » est une vraie réponse (24-09) : sans cette liste, un relevé vide ne
# touchait pas la table, et le dernier service en échec (ou la dernière adresse bannie) y restait pour toujours —
# openipmi, désactivé à 05:00, rouvrait « Service en échec » toute la journée sur Orion.
_TABLES_INSTANTANE = {"failed_units", "fail2ban_banned_ips", "cassandra_config", "reverse_proxies", "active_sessions"}      # active_sessions : sans session ouverte, la dernière partie ne reste pas affichée      # cassandra_config : sur une machine V19, « rien » est la réponse, et l'ancienne ligne « fichier absent » doit partir


def save_many(table: str, rows: list):
    """Remplace toutes les lignes d'une table par rows (DELETE + executemany batch)."""
    if not rows:
        if table in _TABLES_INSTANTANE:
            conn = get_conn()
            try:
                conn.execute(f"DELETE FROM {table}")
                conn.commit()
            except Exception as e:
                print(f"[DB] save_many({table}) vidage : {e}", file=sys.stderr)
            finally:
                conn.close()
        return
    conn = get_conn()
    try:
        cols  = list(rows[0].keys())
        # AUTO-MIGRATION : ajoute les colonnes manquantes pour absorber toute dérive de
        # schéma (ex: le code produit 'aliases' mais la table ne l'a pas). Évite les
        # erreurs 'has no column named X' qui vidaient la table en silence.
        try:
            existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for c in cols:
                if c not in existing:
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN "{c}"')
                    print(f"[DB] {table}: colonne '{c}' ajoutée (auto-migration)", file=sys.stderr)
        except Exception as _me:
            print(f"[DB] {table}: auto-migration impossible: {_me}", file=sys.stderr)
        place = ",".join(["?"] * len(cols))
        # PERF[O3]: pré-calcul des valeurs hors lock DB pour minimiser le temps de transaction
        values = [[r.get(c) for c in cols] for r in rows]
        conn.execute("BEGIN")
        conn.execute(f"DELETE FROM {table}")
        conn.executemany(
            f"INSERT INTO {table} ({','.join(cols)}) VALUES ({place})",
            values
        )
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"[DB] save_many({table}) erreur: {e}", file=sys.stderr)
        noter_capteur(table, False, erreur="écriture en base : %s" % e)
    finally:
        conn.close()

save_volatile = save_many


def _point(nom, entree):
    """Les points d'évolution du Sensorium : le service du noyau (disjoncteur, ombre, routage) sur le stock d'EC, ou à défaut la référence du dépôt. Voir CN_points_sensorium.py."""
    return _points_sensorium.appeler(nom, entree, os.environ.get("CASSANDRA_DATA_DIR"))


def compute_health_score(metrics, ssl_certs, services, fail2ban, smart, sysctl, dns, oom_count, failed_count):
    """Calcul du score de santé (0–100). Le calcul est un POINT D'ÉVOLUTION : points/EC_sante.py."""
    return _point("sante", {"metrics": metrics, "ssl_certs": ssl_certs, "services": services, "fail2ban": fail2ban, "smart": smart, "sysctl": sysctl, "dns": dns, "oom_count": oom_count, "failed_count": failed_count})["valeur"]


def save_health_score(score_data):
    import json as _json
    conn = get_conn()
    breakdown_json = _json.dumps(score_data.get("breakdown", {}))
    conn.execute(
        "INSERT INTO health_scores (ts, score, breakdown, alerts_count, status) "
        "VALUES (?,?,?,?,?)",
        (datetime.now().isoformat(), score_data["score"], breakdown_json,
         score_data.get("alerts_count", 0), score_data["status"])
    )
    # Purge par le temps (RETENTION_HEALTH_DAYS), dans run_retention_vacuum : le plafond de 2880
    # lignes ne gardait que dix jours de la courbe « Score de santé ».
    conn.commit()
    conn.close()


def record_change(entity_type, entity_name, change_type, new_val=None, severity="info"):
    conn = get_conn()
    conn.execute(
        "INSERT INTO changelog (ts, entity_type, entity_name, change_type, new_value, severity) "
        "VALUES (?,?,?,?,?,?)",
        (datetime.now().isoformat(), entity_type, entity_name, change_type, new_val, severity)
    )
    conn.commit()
    conn.close()


# PERF[O5]: detect_diff() — N appels record_change() (N connexions DB) → 1 seule transaction.
# Avant : pour chaque entité ajoutée/supprimée → ouverture connexion, INSERT, commit, close.
#         K changements = K connexions DB.
# Après : toutes les modifications dans une seule connexion + une seule transaction.
# Gain  : K connexions → 1. Sur 50 changements : ~500ms → ~10ms.
def detect_diff(entity_type: str, current_names: list):
    """Enregistre dans changelog les ajouts/suppressions d'entités — batché en 1 transaction."""
    if not current_names:
        return
    try:
        conn = get_conn()
        rows = conn.execute(
            "SELECT entity_name FROM changelog WHERE entity_type=? "
            "ORDER BY id DESC LIMIT 500", (entity_type,)
        ).fetchall()
        known = {r[0] for r in rows}
        current_set = set(current_names)
        now = datetime.now().isoformat()

        # PERF[O5]: collecte toutes les insertions, puis executemany en une transaction
        inserts = []
        for name in current_set - known:
            inserts.append((now, entity_type, name, "added",   None, "info"))
        for name in known - current_set:
            inserts.append((now, entity_type, name, "removed", None, "warning"))

        if inserts:
            conn.executemany(
                "INSERT INTO changelog (ts, entity_type, entity_name, change_type, new_value, severity) "
                "VALUES (?,?,?,?,?,?)",
                inserts
            )
            conn.commit()
        conn.close()
    except Exception as e:
        print(f"[DIFF] {entity_type}: {e}", file=sys.stderr)


# ============================================================
# SENSORIUM — MODÈLE DU MONDE (état courant grounded + changements de valeur)
# ============================================================
# LE JOURNAL DES CHANGEMENTS DIT CE QUI CHANGE D'ÉTAT, PAS CE QUI BOUGE (08-10) : la charge CPU qui passe de
# 2 % à 3 % écrivait une ligne toutes les 30 s — 7 193 par jour, qui noyaient les vrais changements (un
# service tombé, un port ouvert). Une mesure continue n'entre au journal que si sa GRAVITÉ change.
_WORLD_CONTINUS = ("resource", "prevision", "controle", "erreurs", "trafic", "application", "exposition_mesure")
_WORLD_CONTINUS_CLES = ("system.uptime",)


def _world_maintenant() -> str:
    """L'heure du relevé, en UTC (08-10). Écrite en heure locale, elle était lue comme de l'UTC par la perception
    de Cassandra : à Paris, tout relevé paraissait deux heures plus jeune, et un état figé depuis 1 h 50
    s'affichait « relevé il y a 0 s »."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_world(conn, key, category, value, detail=None, severity="info", vus=None):
    """Upsert une entrée du world model sur la connexion fournie. Un changement d'état (valeur, ou gravité pour
    une mesure continue) va au journal des changements, une apparition aussi. `vus` reçoit la clé : ce qui n'y
    est pas à la fin d'une construction a disparu. Robuste : n'élève jamais."""
    try:
        if vus is not None:
            vus.add(key)
        value = "" if value is None else str(value)[:500]
        now = _world_maintenant()
        local = datetime.now().isoformat()
        row = conn.execute("SELECT value, severity, detail FROM world_model WHERE wkey=?", (key,)).fetchone()
        det = json.dumps(detail, ensure_ascii=False) if detail is not None else None
        continu = category in _WORLD_CONTINUS or key in _WORLD_CONTINUS_CLES
        if row is None:
            # UNE MESURE QUI NAÎT n'a pas de cause (09-10) : seule une chose du monde qui apparaît en panne en a.
            if severity == "warning" and category in _CAUSES_NAISSANCE:
                try:
                    causes = causes_probables(conn, key, local)
                    if causes:
                        d = dict(detail) if isinstance(detail, dict) else {}
                        d["causes_probables"] = causes
                        det = json.dumps(d, ensure_ascii=False)
                except Exception:
                    pass
            conn.execute(
                "INSERT INTO world_model (wkey, category, value, detail, severity, source, observed_at, updated_at) "
                "VALUES (?,?,?,?,?, 'observed', ?, ?)",
                (key, category, value, det, severity, now, now))
            if not continu:
                conn.execute(
                    "INSERT INTO changelog (ts, entity_type, entity_name, change_type, old_value, new_value, severity) "
                    "VALUES (?,?,?,?,?,?,?)", (local, category, key, "added", None, value, severity))
        elif row[0] != value or row[1] != severity:
            if severity == "warning" and row[1] != "warning" and category not in ("capteur", "prevision"):
                # L'ENTITÉ PASSE EN ALERTE : qu'est-ce qui a changé juste avant ?
                try:
                    causes = causes_probables(conn, key, local)
                    if causes:
                        d = dict(detail) if isinstance(detail, dict) else ({"valeur": detail} if detail is not None else {})
                        d["causes_probables"] = causes
                        det = json.dumps(d, ensure_ascii=False)
                        conn.execute("INSERT INTO correlations (ts, entite, alerte, causes) VALUES (?,?,?,?)",
                                     (local, key, value, json.dumps(causes, ensure_ascii=False)))
                except Exception as _ce:
                    print(f"[CAUSES] {key} : {_ce}", file=sys.stderr)
            if severity == "warning" and row[1] == "warning" and row[2] and "causes_probables" in str(row[2]):
                # toujours en alerte : la cause trouvée au passage en alerte reste attachée
                try:
                    d = dict(detail) if isinstance(detail, dict) else {}
                    d["causes_probables"] = json.loads(row[2]).get("causes_probables")
                    det = json.dumps(d, ensure_ascii=False)
                except Exception:
                    pass
            conn.execute(
                "UPDATE world_model SET value=?, detail=?, severity=?, observed_at=?, updated_at=? WHERE wkey=?",
                (value, det, severity, now, now, key))
            if not continu or row[1] != severity:
                conn.execute(
                    "INSERT INTO changelog (ts, entity_type, entity_name, change_type, old_value, new_value, severity) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (local, category, key, "modified", str(row[0])[:500], value, severity))
        else:
            conn.execute("UPDATE world_model SET observed_at=? WHERE wkey=?", (now, key))
    except Exception as e:
        print(f"[WORLD] upsert {key}: {e}", file=sys.stderr)


def _world_elaguer(conn, prefixe: str, vus: set) -> int:
    """Ce que la source ne rapporte plus a disparu : on le retire, et on le dit au journal. Sans cela, le modèle
    gardait 551 ports pour 39 ouverts, et un site retiré le 1er octobre y vivait encore (08-10)."""
    n = 0
    local = datetime.now().isoformat()
    for wk, cat, val in conn.execute("SELECT wkey, category, value FROM world_model WHERE wkey LIKE ?",
                                     (prefixe + "%",)).fetchall():
        if wk not in vus:
            conn.execute("DELETE FROM world_model WHERE wkey=?", (wk,))
            if cat not in _WORLD_CONTINUS and not (prefixe == "port." and n > 50):
                conn.execute(
                    "INSERT INTO changelog (ts, entity_type, entity_name, change_type, old_value, new_value, severity) "
                    "VALUES (?,?,?,?,?,?,?)", (local, cat, wk, "removed", str(val)[:500], None, "info"))
            n += 1
    return n


def _pf_verdict(lignes: list) -> dict:
    """Le verdict d'un `iptables -S` : chaque règle atteinte depuis INPUT, sous-chaînes dépliées. La règle (même que `_pf_parcours`
    dans cassandra.py, onglet Sécurité) est un POINT D'ÉVOLUTION : points/EC_sys_formes.py."""
    return _sys_formes("verdict_pare_feu", lignes=lignes)


def _duree_txt(sec) -> str:
    """_duree_txt. Le calcul est un POINT D'ÉVOLUTION : points/EC_duree_txt.py."""
    return _point("duree_txt", {"sec": sec})["valeur"]


_WORLD_VERROU = threading.Lock()
_WORLD_REDEMANDE = [False]


# LE DÉMON SE RELANCE SEUL QUAND IL NE RELÈVE PLUS (11-11-2026). Le battement du watchdog dit seulement que la boucle tourne : pendant quatorze
# heures, chaque construction du monde a échoué (la livraison d'où il lisait ses fichiers avait été effacée par des déploiements), il répondait
# sur sa socket, et servait des relevés figés sans que rien ne le relance. Désormais il compte ses constructions ratées d'affilée et sort de
# lui-même : systemd (`Restart=on-failure`) le relance, sur la livraison courante. Garde-fou : au plus RELANCES_AUTO_MAX par heure ; au-delà il
# reste debout et le dit une fois (le noyau, lui, voit des relevés figés et alerte : c'est qu'une relance ne suffit pas).
MONDE_ECHECS_MAX = 6          # six constructions ratées d'affilée, une toutes les trente secondes : trois minutes sans un relevé neuf
MONDE_ECHECS_PERDU = 2        # ses propres fichiers ont disparu : inutile d'attendre, rien ne reviendra sans relance
RELANCES_AUTO_MAX = 3
_MONDE = {"echecs": 0, "dit": False}
_sortir = os._exit            # la construction tourne dans un fil : `sys.exit` n'arrêterait que lui


def _fichier_relances() -> str:
    return os.path.join(os.path.dirname(DB_PATH) or ".", "relances_auto.json")


def _relances_auto() -> list:
    """Les instants des relances que le démon s'est données lui-même depuis une heure."""
    try:
        with open(_fichier_relances(), encoding="utf-8") as f:
            l = json.load(f)
    except (OSError, ValueError):
        return []
    maintenant = time.time()
    return [t for t in l if isinstance(t, (int, float)) and 0 <= maintenant - t < 3600] if isinstance(l, list) else []


def _monde_reussi():
    _MONDE["echecs"], _MONDE["dit"] = 0, False


def _monde_echec(erreur) -> bool:
    """Une construction du monde vient d'échouer. Rend vrai si le démon s'est relancé (au banc, où `_sortir` est remplacé)."""
    _MONDE["echecs"] += 1
    perdu = isinstance(erreur, FileNotFoundError) or "No such file or directory" in str(erreur)
    if _MONDE["echecs"] < (MONDE_ECHECS_PERDU if perdu else MONDE_ECHECS_MAX):
        return False
    recentes = _relances_auto()
    if len(recentes) >= RELANCES_AUTO_MAX:
        if not _MONDE["dit"]:
            _MONDE["dit"] = True
            print("[COLLECTOR] le monde échoue toujours après %d relances en une heure : je reste debout, sans me relancer encore" % len(recentes), file=sys.stderr)
        return False
    try:
        with open(_fichier_relances(), "w", encoding="utf-8") as f:
            json.dump(recentes + [time.time()], f)
    except OSError:
        pass
    print("[COLLECTOR] %d constructions du monde ratées d'affilée (%s) : je me relance" % (_MONDE["echecs"], str(erreur)[:160]), file=sys.stderr)
    _sortir(75)
    return True


def build_world_model():
    """Une seule construction à la fois. Appelé par la boucle (toutes les 30 s) et par les deux vigies : sans verrou, deux
    constructions tenaient chacune une transaction d'écriture et se bloquaient (« database is locked »), et une construction lente
    voyait les fils s'empiler. Une demande reçue pendant une construction en provoque une nouvelle juste après (au plus 3 d'affilée)."""
    if not _WORLD_VERROU.acquire(blocking=False):
        _WORLD_REDEMANDE[0] = True
        return
    try:
        for _ in range(3):
            _WORLD_REDEMANDE[0] = False
            _construire_world_model()
            if not _WORLD_REDEMANDE[0]:
                break
    finally:
        _WORLD_VERROU.release()


def _construire_world_model():
    """Dérive l'état courant compact (clé→valeur) depuis les tables collectées, en UNE transaction. Chaque
    famille est isolée : un échec n'empêche jamais les autres. Une famille relue sans erreur est ÉLAGUÉE : ce
    qu'elle ne rapporte plus disparaît du modèle. C'est le socle « vérité-terrain » de la perception."""
    try:
        conn = get_conn()
    except Exception:
        return
    familles_ok = []          # (préfixe, clés vues) des familles relues sans erreur

    def _q(sql, *p):
        """Rend (lignes, ok) : une table absente n'est pas une famille vide."""
        try:
            return conn.execute(sql, p).fetchall(), True
        except Exception:
            return [], False

    def _famille(prefixe, lignes_ok, remplir):
        lignes, ok = lignes_ok
        vus = set()
        try:
            remplir(lignes, vus)
        except Exception as e:
            print(f"[WORLD] {prefixe} : {e}", file=sys.stderr)
            return
        if ok:
            familles_ok.append((prefixe, vus))

    def U(key, cat, val, vus, sev="info", detail=None):
        upsert_world(conn, key, cat, val, detail=detail, severity=sev, vus=vus)

    try:
        divers = set()
        # Identité système
        try:
            u = os.uname()
            U("system.hostname", "system", u.nodename, divers)
            U("system.kernel", "system", u.release, divers)
        except Exception:
            pass
        st, _ok = _q("SELECT uptime_s, reboot_required, reboot_pkgs, tailscale, tailscale_ip FROM system_state LIMIT 1")
        if st:
            r = st[0]
            if r["uptime_s"] is not None:
                U("system.uptime", "system", _duree_txt(r["uptime_s"]), divers)
            U("system.redemarrage_requis", "system",
              ("oui (%s)" % r["reboot_pkgs"]) if r["reboot_required"] and r["reboot_pkgs"] else ("oui" if r["reboot_required"] else "non"),
              divers, sev="warning" if r["reboot_required"] else "info")
            if r["tailscale"]:
                U("system.tailscale", "system", "%s · %s" % (r["tailscale"], r["tailscale_ip"] or "?"), divers,
                  sev="info" if r["tailscale"] == "Running" else "warning")
        # Ressources (dernière métrique)
        m, _ok = _q("SELECT cpu_pct, ram_pct, disk_pct, swap_pct, load_1m, ram_used_gb, ram_total_gb, "
                    "disk_used_gb, disk_total_gb FROM metrics_realtime ORDER BY id DESC LIMIT 1")
        if m:
            r = m[0]
            def _sev(p, thr=90):
                return "warning" if (isinstance(p, (int, float)) and p >= thr) else "info"
            U("cpu.load", "resource", "%.0f%%" % (r["cpu_pct"] or 0), divers, _sev(r["cpu_pct"]))
            U("ram.usage", "resource", "%.0f%% (%.1f/%.1f Go)" % (r["ram_pct"] or 0, r["ram_used_gb"] or 0, r["ram_total_gb"] or 0),
              divers, _sev(r["ram_pct"]))
            U("disk./.usage", "resource", "%.0f%% (%.0f/%.0f Go)" % (r["disk_pct"] or 0, r["disk_used_gb"] or 0, r["disk_total_gb"] or 0),
              divers, _sev(r["disk_pct"]))
            U("swap.usage", "resource", "%.0f%%" % (r["swap_pct"] or 0), divers, _sev(r["swap_pct"], 50))
            U("load.1m", "resource", str(r["load_1m"] or 0), divers)

        # Services systemd — TOUS, avec leur activation au démarrage. Un service activé mais arrêté (hors
        # tâches ponctuelles) est un signal ; un service en échec, une alerte.
        def _services(lignes, vus):
            for r in lignes:
                nm = (r["name"] or "").strip()
                if not nm:
                    continue
                act, sub, ufs, typ = r["status"] or "?", r["sub_state"] or "", r["unit_file_state"] or "", r["unit_type"] or ""
                val = act + (" (%s)" % sub if sub and sub != act else "") + (" · %s au démarrage" % {
                    "enabled": "activé", "disabled": "désactivé", "static": "statique", "masked": "masqué"}.get(ufs, ufs) if ufs else "")
                grave = act == "failed" or (ufs == "enabled" and act == "inactive" and typ not in ("oneshot", ""))
                U("service.%s" % nm, "service", val, vus, "warning" if grave else "info",
                  detail={"description": r["description"] or ""} if r["description"] else None)
        _famille("service.", _q("SELECT name, status, sub_state, unit_file_state, unit_type, description FROM system_services"), _services)

        # Unités en échec : le compte ET les noms
        def _echecs(lignes, vus):
            noms = [r["unit"] for r in lignes]
            U("systemd.failed_units", "system", ("%d : %s" % (len(noms), ", ".join(noms[:8]))) if noms else "0",
              vus, "warning" if noms else "info")
        _famille("systemd.", _q("SELECT unit FROM failed_units WHERE active_state='failed'"), _echecs)

        # Conteneurs docker
        def _docker(lignes, vus):
            for r in lignes:
                nm = (r["name"] or "").strip()
                if nm:
                    stt = r["status"] or "?"
                    grave = not stt.startswith("Up") or "unhealthy" in stt
                    U("docker.%s" % nm, "service", stt + (" · %s" % r["image"] if r["image"] else ""), vus,
                      "warning" if grave else "info")
        _famille("docker.", _q("SELECT name, status, image FROM docker_containers"), _docker)

        # Certificats (expiration), indexés pour les sites
        jours_ssl = {}
        def _ssl(lignes, vus):
            ecrits = set()
            for r in lignes:
                d = (r["domain"] or "").strip().lower()
                dl = r["days_left"]
                # Tous les noms du certificat (SAN), pas seulement le premier : un site couvert par un certificat multi-domaines ou par
                # un joker (*.exemple.fr) affichait « ssl oui » sans ses jours. Tri croissant : le plus proche de l'échéance gagne.
                sans = [n.strip().lower() for n in ((r["sans"] if "sans" in r.keys() else "") or "").split(",") if n.strip()]
                for n in [d] + sans:
                    if n and n not in jours_ssl:
                        jours_ssl[n] = dl
                if d and d not in ecrits:
                    ecrits.add(d)
                    U("ssl.%s" % d, "security", "%s jours" % dl, vus,
                      "warning" if (isinstance(dl, (int, float)) and dl <= 14) else "info")
        _lig_ssl = _q("SELECT domain, days_left, sans FROM ssl_certificates WHERE days_left IS NOT NULL ORDER BY days_left ASC")
        if not _lig_ssl[1]:           # table d'avant la colonne `sans` (ajoutée au premier relevé)
            _lig_ssl = _q("SELECT domain, days_left FROM ssl_certificates WHERE days_left IS NOT NULL ORDER BY days_left ASC")
        _famille("ssl.", _lig_ssl, _ssl)

        def _jours_pour(nom):
            nom = nom.lower()
            if nom in jours_ssl:
                return jours_ssl[nom]
            return jours_ssl.get("*." + nom.split(".", 1)[1]) if "." in nom else None      # un joker couvre le site

        # Sites web : la réponse HTTP mesurée, le certificat, le serveur, le CMS quand il est reconnu
        cms_de = {}
        try:
            for r in _q("SELECT domain, cms_type, version FROM cms_sites"):
                if r["domain"] and r["cms_type"]:
                    cms_de[r["domain"].strip().lower()] = ("%s %s" % (r["cms_type"], r["version"] or "")).strip()
        except Exception:
            pass

        def _web(lignes, vus):
            for r in lignes:
                d = (r["domain"] or "").strip()
                if not d:
                    continue
                code = r["http_code"] if "http_code" in r.keys() else None
                stt = (r["reponse"] if "reponse" in r.keys() and r["reponse"] else None) or "déclaré (non sondé)"
                morceaux = [("%s (HTTP %s)" % (stt, code)) if code and code != "000" else stt]
                if r["ssl_enabled"]:
                    dl = _jours_pour(d)
                    morceaux.append("ssl oui" + (" · %s j" % dl if dl is not None else ""))
                else:
                    morceaux.append("ssl non")
                if r["php_version"]:
                    morceaux.append("php %s" % r["php_version"])
                if d.lower() in cms_de:
                    morceaux.append(cms_de[d.lower()])
                grave = stt.startswith("ne répond") or stt.startswith("erreur")
                U("web.%s" % d, "web", " · ".join(morceaux), vus, "warning" if grave else "info")
        _famille("web.", _q("SELECT * FROM web_sites"), _web)

        # Ports à l'écoute — TCP, et UDP hors plage éphémère (un port UDP tiré au hasard à chaque redémarrage
        # de tailscaled n'est pas un fait sur la machine)
        def _ports(lignes, vus):
            par_port = {}
            for r in lignes:
                if r["port"] is None:
                    continue
                proto = (r["protocol"] or "").lower()
                if proto.startswith("udp") and int(r["port"]) >= 32768:
                    continue
                par_port.setdefault(int(r["port"]), set()).add("%s %s" % (r["process"] or "?", "udp" if proto.startswith("udp") else "tcp"))
            for port, quoi in par_port.items():
                U("port.%s" % port, "network", ", ".join(sorted(quoi)), vus)
        _famille("port.", _q("SELECT port, protocol, process FROM open_ports"), _ports)

        # Sysctl sécurité
        def _sysctl(lignes, vus):
            for r in lignes:
                pr = (r["param"] or "").strip()
                if pr:
                    U("security.%s" % pr, "security", "%s (%s)" % (r["value"], r["status"]), vus,
                      "warning" if r["status"] == "critical" else "info")
        _famille("security.", _q("SELECT param, value, status FROM sysctl_security"), _sysctl)

        # Flotte (Tailscale)
        def _flotte(lignes, vus):
            for r in lignes:
                nm = (r["name"] or "").strip()
                if not nm:
                    continue
                mobile = "|mobile" in (r["dns_name"] or "")
                if mobile and not r["online"]:
                    # Un téléphone coupe sa liaison Tailscale à chaque veille : il bascule des dizaines de fois par jour. Tant qu'il a été vu dans les six dernières heures,
                    # sa ligne ne change pas (ni en ligne, ni hors ligne) : sinon chaque veille ferait une notification.
                    try:
                        vu_s = (datetime.now(timezone.utc) - datetime.strptime(r["last_seen"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)).total_seconds() if r["last_seen"] else None
                    except Exception:
                        vu_s = None
                    if vu_s is None or vu_s < 6 * 3600:
                        U("fleet.%s" % nm, "fleet", "mobile, vu dans les 6 dernières heures", vus)
                    else:
                        U("fleet.%s" % nm, "fleet", "mobile, pas vu depuis plus de 6 heures", vus)
                    continue
                if r["online"]:
                    U("fleet.%s" % nm, "fleet", "mobile, vu dans les 6 dernières heures" if mobile else "en ligne", vus)
                    continue
                # UNE ABSENCE N'EST PAS UNE PANNE (09-10) : « claude-cloud », parti le 08-10, serait resté en
                # alerte pour toujours. Un serveur absent alerte ; un autre appareil, seulement le premier jour.
                serveur = "|serveur" in (r["dns_name"] or "")
                age = None
                try:
                    age = (datetime.now(timezone.utc) - datetime.strptime(r["last_seen"][:19], "%Y-%m-%dT%H:%M:%S")
                           .replace(tzinfo=timezone.utc)).total_seconds() if r["last_seen"] else None
                except Exception:
                    age = None
                depuis = (" depuis %s" % _duree_txt(age)) if age is not None else ""
                if serveur or age is None or age < 86400:
                    U("fleet.%s" % nm, "fleet", "hors ligne%s" % depuis, vus, "warning")
                else:
                    U("fleet.%s" % nm, "fleet", "absent%s (dernière présence le %s UTC)" % (depuis, r["last_seen"][:16].replace("T", " ")), vus)
        lignes_flotte = _q("SELECT name, online, last_seen, dns_name FROM tailscale_peers")
        if lignes_flotte[0]:      # Tailscale muet : on n'efface pas la flotte sur un silence
            _famille("fleet.", lignes_flotte, _flotte)

        # Config de Cassandra : posée / vide, valeur des seules clés sans secret
        def _config(lignes, vus):
            for r in lignes:
                cle = r["cle"]
                if cle == "__fichier__":
                    U("config.fichier", "config", "%s%s" % (r["etat"], (" · " + r["valeur"]) if r["valeur"] else ""), vus,
                      "info" if r["etat"] == "ok" else "warning")
                else:
                    U("config.%s" % cle, "config", (r["valeur"] if r["valeur"] else r["etat"]), vus)
        _famille("config.", _q("SELECT cle, etat, valeur FROM cassandra_config"), _config)

        # Logiciels : installés OU absents (l'absence est un fait qu'on cite)
        def _logiciels(lignes, vus):
            for r in lignes:
                U("logiciel.%s" % r["nom"], "logiciel", ("installé (%s)" % r["chemin"]) if r["installe"] else "absent", vus)
        _famille("logiciel.", _q("SELECT nom, installe, chemin FROM logiciels"), _logiciels)

        # Mises à jour en attente (tout gestionnaire)
        maj, _ok = _q("SELECT * FROM apt_updates LIMIT 1")
        if maj:
            r = maj[0]
            gest = r["gestionnaire"] if "gestionnaire" in r.keys() and r["gestionnaire"] else "apt"
            U("maj.paquets", "system", "%d en attente (%s), dont %d de sécurité%s" % (
                r["total"] or 0, gest, r["securite"] or 0, (" : %s" % r["paquets"]) if r["paquets"] else ""),
              divers, "warning" if (r["securite"] or 0) else "info")

        # Systèmes de fichiers : remplissage et inodes, chacun
        def _montages(lignes, vus):
            for r in lignes:
                mp = r["mountpoint"]
                ino = r["inode_pct"] if "inode_pct" in r.keys() else None
                val = "%.0f%% (%.0f/%.0f Go, %s)" % (r["percent"] or 0, r["used_gb"] or 0, r["total_gb"] or 0, r["fstype"] or "?")
                if ino is not None:
                    val += " · inodes %.0f%%" % ino
                grave = (r["percent"] or 0) >= 90 or (ino or 0) >= 90
                U("montage.%s" % mp, "resource", val, vus, "warning" if grave else "info")
        _famille("montage.", _q("SELECT * FROM system_mounts"), _montages)

        # RAID et pools ZFS
        def _stockage(lignes, vus):
            for r in lignes:
                sain = r["etat"] in ("active", "online", "clean")
                U("stockage.%s" % r["nom"], "storage", "%s · %s%s" % (r["type"], r["etat"], (" · " + r["detail"]) if r["detail"] else ""),
                  vus, "info" if sain else "warning")
        _famille("stockage.", _q("SELECT nom, type, etat, detail FROM storage_health"), _stockage)

        # Interfaces réseau
        def _interfaces(lignes, vus):
            for r in lignes:
                U("interface.%s" % r["nom"], "network", "%s%s%s" % (r["etat"], (" · " + r["adresses"]) if r["adresses"] else "",
                  " · route par défaut" if r["route_defaut"] else ""), vus,
                  "warning" if (r["route_defaut"] and r["etat"] not in ("up", "unknown")) else "info")
        _famille("interface.", _q("SELECT nom, etat, adresses, route_defaut FROM interfaces"), _interfaces)

        # Matériel, heure, OS, pare-feu, protections du noyau
        hw, _ok = _q("SELECT * FROM hardware_state LIMIT 1")
        if hw:
            r = hw[0]
            if r["os"]:
                U("system.os", "system", "%s · %s%s" % (r["os"], r["arch"] or "?", (" · " + r["virtualisation"]) if r["virtualisation"] and r["virtualisation"] != "none" else ""), divers)
            if r["temp_max"] is not None:
                U("system.temperature", "resource", "%.0f °C au plus chaud" % r["temp_max"], divers,
                  "warning" if r["temp_max"] >= 85 else "info")
            if r["batterie"]:
                U("system.batterie", "resource", r["batterie"], divers)
            if r["heure_synchro"]:
                U("system.heure", "system", "synchronisée" if r["heure_synchro"] == "oui" else "NON synchronisée",
                  divers, "info" if r["heure_synchro"] == "oui" else "warning")
            if r["fuseau"]:
                U("system.fuseau", "system", r["fuseau"], divers)
            if r["securite_noyau"]:
                U("system.protection_noyau", "security", r["securite_noyau"], divers)

        # Exposition : chaque port, qui peut l'atteindre ; un service sensible joignable depuis Internet est une alerte
        def _expo(lignes, vus):
            for r in lignes:
                U("exposition.%s" % r["port"], "exposition", r["valeur"], vus,
                  "warning" if (r["public"] and r["sensible"]) else "info")
        _famille("exposition.", _q("SELECT port, valeur, public, sensible FROM exposition"), _expo)

        # Disques : santé SMART réelle
        def _smart(lignes, vus):
            for r0 in lignes:
                r = {k_: r0[k_] for k_ in r0.keys()}
                for k_ in ("usure_pct", "power_on_hours", "temperature", "reallocated_sectors", "pending_sectors", "uncorrectable", "model"):
                    r.setdefault(k_, None)       # une table d'avant la migration (colonnes ajoutées au premier relevé)
                morceaux = [r["health"] or "?"]
                if r["usure_pct"] is not None:
                    morceaux.append("usure %s %%" % r["usure_pct"])
                if r["power_on_hours"]:
                    morceaux.append("%s h de fonctionnement (%.1f ans)" % (r["power_on_hours"], r["power_on_hours"] / 8766.0))
                if r["temperature"] is not None:
                    morceaux.append("%s °C" % r["temperature"])
                for lib, k_ in (("secteurs réalloués", "reallocated_sectors"), ("en attente", "pending_sectors"), ("erreurs incorrigibles", "uncorrectable")):
                    if r[k_]:
                        morceaux.append("%s %s" % (r[k_], lib))
                grave = r["health"] == "FAILED" or (r["pending_sectors"] or 0) > 0 or (r["uncorrectable"] or 0) > 0 \
                    or (r["reallocated_sectors"] or 0) >= 10 or (r["usure_pct"] or 0) >= 90 or (r["temperature"] or 0) >= 65
                U("disque_sante.%s" % r["device"].replace("/dev/", ""), "storage", "%s · %s" % (r["model"] or r["device"], " · ".join(morceaux)), vus,
                  "warning" if grave else "info")
        _famille("disque_sante.", _q("SELECT * FROM disk_smart"), _smart)

        # PHP-FPM : processus par pool et saturation
        def _fpm(lignes, vus):
            for r in lignes:
                mx = r["max_children"] if "max_children" in r.keys() else None
                n = r["total_processes"] or 0
                sat = r["slow_requests"] or 0
                val = "%d processus%s · %d en cours" % (n, (" sur %d max" % mx) if mx else "", r["active_processes"] or 0)
                if sat:
                    val += " · plafond atteint %d fois aujourd'hui" % sat
                U("php_fpm.%s" % r["pool"], "service", val, vus, "warning" if sat else "info")
        _famille("php_fpm.", _q("SELECT * FROM phpfpm_pools"), _fpm)

        # Mesures diverses (courriel, SSH, conteneurs, certbot, journaux)
        def _diverses(lignes, vus):
            for r in lignes:
                U(r["cle"], r["categorie"] or "divers", r["valeur"], vus, r["severite"] or "info")
        for _pref in PREFIXES_DIVERSES:
            _famille(_pref, _q("SELECT cle, categorie, valeur, severite FROM mesures_diverses WHERE cle LIKE ?", _pref + "%"), _diverses)

        # Clés SSH autorisées, une par une : une clé ajoutée ou retirée entre au journal des changements
        def _cles(lignes, vus):
            # Une clé APPARUE il y a moins de 24 h est une alerte (sécurité : notifiée sans délai) — si c'est vous,
            # « Accepter » la fait taire.
            recentes = set()
            try:
                lim = (datetime.now() - timedelta(hours=24)).isoformat()
                # La PREMIÈRE prise de connaissance (toutes les clés vues d'un coup quand le capteur est né) n'est pas
                # un ajout : on écarte les « apparitions » de la minute du tout premier relevé.
                conn.execute("CREATE TABLE IF NOT EXISTS world_meta (cle TEXT PRIMARY KEY, valeur TEXT)")
                m_ = conn.execute("SELECT valeur FROM world_meta WHERE cle='cle_ssh_connues_depuis'").fetchone()
                if not m_:
                    # Premier passage de ce code : les clés présentes MAINTENANT sont la référence. Ce qui apparaîtra
                    # après ce repère est un ajout ; ce qui est apparu avant (la naissance du capteur) n'en est pas un.
                    conn.execute("INSERT INTO world_meta (cle, valeur) VALUES ('cle_ssh_connues_depuis', ?)", (datetime.now().isoformat(),))
                    seuil = datetime.now().isoformat()
                else:
                    seuil = m_[0]
                recentes = {x[0] for x in conn.execute("SELECT entity_name FROM changelog WHERE entity_name LIKE 'cle_ssh.%' "
                                                        "AND change_type='added' AND ts >= ? AND ts > ?", (lim, seuil)).fetchall()}
            except Exception:
                pass
            premiere = not conn.execute("SELECT 1 FROM world_model WHERE wkey LIKE 'cle_ssh.%' LIMIT 1").fetchone()
            if premiere:
                try:
                    conn.execute("INSERT OR REPLACE INTO world_meta (cle, valeur) VALUES ('cle_ssh_connues_depuis', ?)", (datetime.now().isoformat(),))
                except Exception:
                    pass
            for r in lignes:
                wk = "cle_ssh.%s.%s" % (r["user"], r["key_hash"][:8])
                nouvelle = (wk in recentes) or (not premiere and not conn.execute("SELECT 1 FROM world_model WHERE wkey=?", (wk,)).fetchone())
                U(wk, "security", "%s %s%s" % (r["key_type"], r["comment"] or "(sans commentaire)", " · NOUVELLE (moins de 24 h)" if nouvelle else ""),
                  vus, "warning" if nouvelle else "info")
        _famille("cle_ssh.", _q("SELECT user, key_type, key_hash, comment FROM ssh_authorized_keys"), _cles)

        # Pare-feu : LE VERDICT EFFECTIF (09-10), pas un nombre de règles — 84 règles ne filtraient rien.
        def _parefeu(lignes, vus):
            par = {}
            for r in lignes:
                par.setdefault(r["tool"] or "?", []).append(r["raw"] or "")
            for outil, nom in (("iptables", "ipv4"), ("ip6tables", "ipv6")):
                if outil not in par:
                    continue
                v = _pf_verdict(par[outil])
                if v["filtre"]:
                    val, sev = "filtre — ce qui n'est pas permis est refusé (politique %s, %d règle%s atteinte%s)" % (
                        v["politique"], v["regles"], "s" if v["regles"] > 1 else "", "s" if v["regles"] > 1 else ""), "info"
                else:
                    val, sev = "OUVERT — rien n'est refusé par défaut (politique %s ; %d règle%s atteinte%s, dont %d qui refuse%s sous condition)" % (
                        v["politique"], v["regles"], "s" if v["regles"] > 1 else "", "s" if v["regles"] > 1 else "",
                        v["refus"], "nt" if v["refus"] > 1 else ""), "warning"
                U("pare_feu.%s" % nom, "security", val, vus, sev, detail={"politique": v["politique"], "regles": v["regles"]})
            # LE SOCLE (09-10) : s'il disparaît, le parc et le témoin sont refusés sans bruit.
            if os.path.exists(_PAREFEU_SOCLE):
                manque = [nom for outil, nom in (("iptables", "IPv4"), ("ip6tables", "IPv6"))
                          if not any(l.strip() == "-A INPUT -j cassandra_socle" for l in par.get(outil, []))]
                U("pare_feu.socle", "security", ("ABSENT en %s : le parc, Docker et les réponses risquent d'être refusés" % " et ".join(manque))
                  if manque else "en place (IPv4 et IPv6)", vus, "warning" if manque else "info")
            if "nftables" in par and "iptables" not in par:
                U("pare_feu.nftables", "security", "%d règles (nftables seul : verdict non calculé)" % len(par["nftables"]), vus)
        _famille("pare_feu.", _q("SELECT tool, action, port, raw FROM firewall_rules"), _parefeu)
        # L'ancienne ligne « system.pare_feu » comptait les règles : elle se taisait sur l'essentiel.
        conn.execute("DELETE FROM world_model WHERE wkey = 'system.pare_feu'")

        # Fail2ban : les adresses bannies maintenant, par prison
        def _f2b(lignes, vus):
            par = {}
            for r in lignes:
                par[r["jail"]] = par.get(r["jail"], 0) + 1
            for j, n in par.items():
                U("fail2ban.%s" % j, "security", "%d adresse%s bannie%s" % (n, "s" if n > 1 else "", "s" if n > 1 else ""), vus)
            if not par:
                U("fail2ban.total", "security", "aucune adresse bannie" if _qui("fail2ban-client") else "fail2ban absent", vus)
        _famille("fail2ban.", _q("SELECT jail FROM fail2ban_banned_ips"), _f2b)

        # Tâches planifiées, par propriétaire
        def _crons(lignes, vus):
            par = {}
            for r in lignes:
                par[r["user"] or "?"] = par.get(r["user"] or "?", 0) + 1
            for u_, n in par.items():
                U("cron.%s" % u_, "system", "%d tâche%s planifiée%s" % (n, "s" if n > 1 else "", "s" if n > 1 else ""), vus)
        _famille("cron.", _q("SELECT user FROM cron_jobs"), _crons)

        # FastPanel : comptes, bases (et leur taille), boîtes mail (et leur remplissage), FTP
        fpv = set()
        for r in _q("SELECT username, status, sites_count, databases_count FROM fastpanel_users")[0]:
            U("fastpanel.compte.%s" % r["username"], "fastpanel", "%s · %s site(s) · %s base(s)" % (r["status"] or "?", r["sites_count"] or 0, r["databases_count"] or 0), fpv)
        for r in _q("SELECT name, size_mb, owner, site FROM fastpanel_databases")[0]:
            U("fastpanel.base.%s" % r["name"], "fastpanel", "%.1f Mo · %s%s" % (float(r["size_mb"] or 0), r["owner"] or "?", (" · " + r["site"]) if r["site"] else ""), fpv)
        for r in _q("SELECT email, quota_mb, used_mb, status FROM fastpanel_mail_accounts")[0]:
            q_, u_ = float(r["quota_mb"] or 0), float(r["used_mb"] or 0)
            pct = (100 * u_ / q_) if q_ else 0
            U("fastpanel.boite.%s" % r["email"], "fastpanel", "%.0f Mo%s · %s" % (u_, (" sur %.0f (%.0f %%)" % (q_, pct)) if q_ else "", r["status"] or "?"), fpv,
              "warning" if pct >= 90 else "info")
        n_ftp = _q("SELECT COUNT(*) AS n FROM fastpanel_ftp_accounts")[0]
        if n_ftp:
            U("fastpanel.ftp", "fastpanel", "%d compte(s) FTP" % n_ftp[0]["n"], fpv)
        if _q("SELECT COUNT(*) FROM fastpanel_users")[1]:
            familles_ok.append(("fastpanel.", fpv))

        # Erreurs des journaux sur l'heure écoulée, par service (la courbe existait, le modèle ne la voyait pas)
        def _erreurs(lignes, vus):
            for r in lignes:
                U("erreurs.%s" % r["service"], "erreurs", "%d erreur%s dans l'heure" % (r["n"], "s" if r["n"] > 1 else ""), vus,
                  "warning" if r["n"] >= 30 else "info")
        _depuis = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        _famille("erreurs.", _q("SELECT service, SUM(COALESCE(count,1)) AS n FROM log_errors WHERE ts >= ? GROUP BY service", _depuis), _erreurs)

        # Contrôles de bout en bout
        def _controles(lignes, vus):
            for r in lignes:
                U("controle.%s" % r["nom"], "controle", r["valeur"], vus, "info" if r["ok"] else "warning")
        _famille("controle.", _q("SELECT nom, ok, valeur FROM controles"), _controles)

        # Sauvegardes : chacune, et la question du sinistre
        def _sauvegardes(lignes, vus):
            hors = False
            for r in lignes:
                if r["hors_machine"] and r["etat"] in ("ok", "configuré"):
                    hors = True
                morceaux = [r["etat"]]
                if r["age_h"] is not None:
                    morceaux.append("dernière il y a %s" % (("%.0f h" % r["age_h"]) if r["age_h"] < 48 else ("%.0f j" % (r["age_h"] / 24))))
                if r["taille_mb"] is not None:
                    morceaux.append("%.0f Mo" % r["taille_mb"] + ((" (précédente %.0f Mo)" % r["taille_prec_mb"]) if r["taille_prec_mb"] else ""))
                if r["hors_machine"]:
                    morceaux.append("hors machine")
                if r["detail"]:
                    morceaux.append(r["detail"])
                U("sauvegarde.%s" % r["source"], "sauvegarde", " · ".join(morceaux), vus,
                  "info" if r["etat"] in ("ok", "configuré") else "warning")
            # La copie hors site que CASSANDRA fait elle-même (rsync vers le NAS, vérifiée) laisse un marqueur : s'il a moins de 48 h, c'est une copie hors machine.
            try:
                with open(_HORSSITE_OK, encoding="utf-8") as _f:
                    _m = json.load(_f)
                if time.time() - float(_m.get("ts") or 0) < 48 * 3600:
                    hors = True
            except Exception:
                pass
            U("sauvegarde.hors_machine", "sauvegarde",
              "oui" if hors else "AUCUNE copie hors de cette machine : un disque mort emporte tout", vus,
              "info" if hors else "warning")
        _famille("sauvegarde.", _q("SELECT * FROM backups_state"), _sauvegardes)

        # Ce qui VA arriver : disque plein, fuite de mémoire, certificat non renouvelé
        def _previsions(lignes, vus):
            for r in lignes:
                U("prevision.%s" % r["cle"], "prevision", r["valeur"], vus, r["severite"] or "info")
        _famille("prevision.", _q("SELECT cle, valeur, severite FROM projections"), _previsions)

        # LE SENSORIUM LUI-MÊME : chaque capteur, sa dernière réussite, son silence ou sa panne
        def _capteurs(lignes, vus):
            maint = datetime.now(timezone.utc)
            for r in lignes:
                fam, per = r["famille"], r["periode_s"] or 300
                ok_ts = r["dernier_ok"]
                age = None
                if ok_ts:
                    try:
                        age = (maint - datetime.strptime(ok_ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)).total_seconds()
                    except Exception:
                        age = None
                en_erreur = bool(r["erreur"]) and (not ok_ts or (r["derniere_erreur"] or "") > ok_ts)
                muet = age is None or age > 3 * per + 60
                vide_suspect = (fam in _CAPTEURS_JAMAIS_VIDES and (r["n_lignes"] or 0) == 0 and (r["n_precedent"] or 0) > 0)
                if en_erreur:
                    val, sev = "en panne depuis %s : %s" % ((r["derniere_erreur"] or "?")[11:16] + " UTC", (r["erreur"] or "")[:160]), "warning"
                elif muet:
                    val, sev = ("muet depuis %s UTC" % ok_ts[11:16]) if ok_ts else "jamais relevé", "warning"
                elif vide_suspect:
                    val, sev = "vide (rendait %d lignes au relevé précédent)" % (r["n_precedent"] or 0), "warning"
                else:
                    val, sev = "ok · toutes les %s" % (("%d s" % per) if per < 60 else ("%d min" % (per // 60))), "info"
                U("capteur.%s" % fam, "capteur", val, vus, sev,
                  detail={"dernier_ok": ok_ts, "lignes": r["n_lignes"], "duree_ms": r["duree_ms"]})
        _famille("capteur.", _q("SELECT * FROM sensor_health"), _capteurs)

        # Santé globale — CE QUE LE SENSORIUM VOIT DE TRAVERS COMPTE AUSSI (09-10) : 100/100 « excellent »
        # avec cinq alertes ouvertes et un pare-feu ouvert ne disait pas la vérité. Les ressources (score
        # calculé au relevé), puis −5 par alerte de CETTE machine (ni la flotte, ni les capteurs), plafonné à
        # −30, et −10 si son pare-feu ne filtre pas.
        h, _ok = _q("SELECT score, status FROM health_scores ORDER BY id DESC LIMIT 1")
        if h:
            base = int(h[0]["score"] or 0)
            alertes = [r[0] for r in conn.execute(
                "SELECT wkey FROM world_model WHERE severity IN ('warning','critical') AND wkey NOT LIKE 'fleet.%' "
                "AND wkey NOT LIKE 'machine.%' AND wkey NOT LIKE 'capteur.%' AND wkey NOT LIKE 'health.%' "
                "AND wkey NOT LIKE 'pare_feu.%'").fetchall()]
            ouvert = conn.execute("SELECT 1 FROM world_model WHERE wkey = 'pare_feu.ipv4' AND value LIKE 'OUVERT%'").fetchone()
            moins = min(30, 5 * len(alertes)) + (10 if ouvert else 0)
            score = max(0, base - moins)
            statut = "critique" if score < 50 else "à surveiller" if score < 75 else "bonne" if score < 90 else "excellente"
            pourquoi = [x for x in ["%d alerte%s" % (len(alertes), "s" if len(alertes) > 1 else "") if alertes else "",
                                    "pare-feu ouvert" if ouvert else "",
                                    ("ressources %d/100" % base) if base < 100 else ""] if x]
            U("health.score", "system", "%d/100 (%s)%s" % (score, statut, (" · " + ", ".join(pourquoi)) if pourquoi else ""),
              divers, "warning" if score < 75 else "info",
              detail={"ressources": base, "alertes": alertes[:20], "pare_feu_ouvert": bool(ouvert)})

        for prefixe, vus in familles_ok:
            _world_elaguer(conn, prefixe, vus)
        conn.commit()
        _monde_reussi()
    except Exception as e:
        print(f"[WORLD] build: {e}", file=sys.stderr)
        _monde_echec(e)
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ============================================================
# SOCKET SERVER
# ============================================================
# LE SOCKET N'APPARTIENT QU'À CELUI QUI L'A CRÉÉ (08-10). Le nettoyage s'enregistrait À L'IMPORT du module : tout
# programme qui importait le collecteur (un banc, un essai, l'autotest) effaçait en sortant le socket du collecteur EN
# SERVICE — Cassandra lisait alors « collecteur muet », et la vigie des alertes devenait aveugle. Désormais, seul le
# serveur qui a lié le socket le retire, et seulement si c'est encore le sien (même inode).
_SOCKET_CREE = {"inode": None}
_SOCKET_MORT_APRES = 20      # secondes : un socket mort plus longtemps arrête le collecteur (systemd le relance)


def cleanup_socket():
    try:
        p = Path(SOCKET_PATH)
        if _SOCKET_CREE["inode"] is not None and p.exists() and p.stat().st_ino == _SOCKET_CREE["inode"]:
            p.unlink()
    except Exception:
        pass


def _socket_intact() -> bool:
    """Le fichier socket existe encore et c'est celui que ce processus a créé (même inode)."""
    try:
        return _SOCKET_CREE["inode"] is not None and os.stat(SOCKET_PATH).st_ino == _SOCKET_CREE["inode"]
    except OSError:
        return False


def _like_echappe(texte: str) -> str:
    """Le texte d'un LIKE pris tel quel : % et _ n'y sont plus des jokers (à employer avec ESCAPE '\\')."""
    return texte.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SharedMemorySocket:
    MAX_CLIENTS = 32          # connexions servies à la fois : au-delà, « BUSY » (un client muet ne peut plus épuiser les fils)

    def __init__(self):
        self.running = True
        self.sock = None
        self.cache = {}
        self.cache_time = 0
        self._cache_lock = threading.Lock()
        self.pret = threading.Event()          # posé quand le socket écoute
        self.erreur = ""                       # pourquoi il n'écoute pas, le cas échéant
        self._places = threading.BoundedSemaphore(self.MAX_CLIENTS)

    def _servir(self, client):
        try:
            self.handle_client(client)
        finally:
            self._places.release()

    def update_cache(self):
        """
        Met à jour le cache socket avec TOUTES les données du dashboard.
        FIX: ajout health_score + health_status (absents → score 0 côté agent).
        FIX: failed_units avec WHERE active_state='failed' (évite comptage fantôme).
        """
        try:
            conn = get_conn()
            hs_row = conn.execute(
                "SELECT score, status FROM health_scores ORDER BY id DESC LIMIT 1"
            ).fetchone()
            remotes_count = 0
            try:
                remotes_count = conn.execute("SELECT COUNT(*) FROM rclone_remotes").fetchone()[0]
            except Exception:
                pass
            with self._cache_lock:
                self.cache = {
                    "timestamp":      datetime.now().isoformat(),
                    "version":        VERSION_DEMON,
                    "sites":          conn.execute("SELECT COUNT(*) FROM web_sites WHERE status='active'").fetchone()[0],
                    "ssl_expiring":   conn.execute("SELECT COUNT(*) FROM ssl_certificates WHERE days_left <= 30").fetchone()[0],   # les certificats DÉJÀ expirés comptent aussi
                    "fail2ban_banned":conn.execute("SELECT COUNT(*) FROM fail2ban_banned_ips").fetchone()[0],
                    "tailscale_peers":conn.execute("SELECT COUNT(*) FROM tailscale_peers WHERE online=1").fetchone()[0],
                    # FIX: WHERE active_state='failed' — ne pas compter les unités historiques
                    "failed_units":   conn.execute("SELECT COUNT(*) FROM failed_units WHERE active_state='failed'").fetchone()[0],
                    "oom_events_24h": self._oom_24h(conn),
                    "remotes":        remotes_count,
                    # FIX CRITIQUE: health_score + health_status inclus dans le cache socket
                    "health_score":   hs_row[0] if hs_row else 0,
                    "health_status":  hs_row[1] if hs_row else "unknown",
                }
            conn.close()
        except Exception as e:
            print(f"[CACHE] Erreur update_cache: {e}")

    @staticmethod
    def _oom_24h(conn) -> int:
        # La colonne ts porte la date de dmesg (« Thu Oct  8 04:08:16 2026 ») : comparée à datetime('now')
        # comme du texte, elle ne voulait rien dire. Le collecteur pose « recent » lui-même.
        try:
            return conn.execute("SELECT COUNT(*) FROM oom_events WHERE recent=1").fetchone()[0]
        except Exception:
            return 0

    def handle_client(self, client):
        try:
            client.settimeout(5)               # un client qui se tait ne retient plus un fil pour toujours
            data = client.recv(4096).decode("utf-8", "replace").strip()
            if not data:
                return

            if data == "PING":
                client.sendall(b"PONG")
            elif data == "GET_METRICS":
                mi   = _read_meminfo()          # PERF[O2]: une seule lecture
                _cpu = get_cpu()
                _ram = get_ram(mi)
                _disk = get_disk()
                _swap = get_swap(mi)
                _l1, _l5, _l15 = get_load()
                client.sendall(json.dumps({
                    "cpu":  _cpu, "ram": _ram["percent"],
                    "disk": _disk["percent"], "swap": _swap["percent"],
                    "load_1m": _l1, "load_5m": _l5, "load_15m": _l15,
                    "ram_total_gb":  _ram["total_gb"],  "ram_used_gb":  _ram["used_gb"],
                    "disk_total_gb": _disk["total_gb"], "disk_used_gb": _disk["used_gb"],
                    "disk_free_gb":  _disk["total_gb"] - _disk["used_gb"],
                    "swap_total_gb": _swap["total_gb"], "swap_used_gb": _swap["used_gb"],
                    "top_processes": get_top_processes(),
                    "processes": get_processes_detail(), "memory": _releves.memoire(mi),
                    "timestamp": time.time(),
                }).encode())
            elif data == "GET_DASHBOARD":
                self.update_cache()
                with self._cache_lock:
                    client.sendall(json.dumps(self.cache).encode())
            elif data.startswith("GET_ENTITY:"):
                entity = data.split(":", 1)[1]
                if entity in SOCKET_ALLOWED_ENTITIES:
                    try:
                        conn = get_conn()
                        rows = conn.execute(f"SELECT * FROM {entity} LIMIT 100").fetchall()
                        conn.close()
                        client.sendall(json.dumps([dict(r) for r in rows]).encode())
                    except Exception:
                        client.sendall(b"[]")
                else:
                    client.sendall(b"[]")
            elif data == "GET_WORLD" or data.startswith("GET_WORLD:"):
                prefix = data.split(":", 1)[1].strip() if ":" in data else ""
                try:
                    conn = get_conn()
                    if prefix:
                        rows = conn.execute(
                            "SELECT wkey, category, value, severity, observed_at, detail FROM world_model "
                            "WHERE wkey LIKE ? ESCAPE '\\' ORDER BY wkey LIMIT 500", (_like_echappe(prefix) + "%",)).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT wkey, category, value, severity, observed_at, detail FROM world_model "
                            "ORDER BY wkey LIMIT 3000").fetchall()
                    conn.close()
                    client.sendall(json.dumps([dict(r) for r in rows]).encode())
                except Exception:
                    client.sendall(b"[]")
            elif data == "GET_SECU":
                # Ce que lit « Sécurité › En images » (17-10) : les totaux d'attaques que le collecteur tient (journaux nginx), les mesures diverses (courriel, box, tailnet),
                # la sauvegarde hors machine. Tout en agrégats : aucune ligne de journal ne sort d'ici.
                try:
                    conn = get_conn()

                    def q(sql, args=()):
                        try:
                            return [dict(r) for r in conn.execute(sql, args).fetchall()]
                        except Exception:
                            return []
                    neuf = "date('now','localtime','-9 days')"
                    ips = q("SELECT ip, SUM(n) n FROM secu_ip WHERE jour >= %s GROUP BY ip ORDER BY n DESC" % neuf)
                    robots = {}
                    for r in q("SELECT site, robot, SUM(n) n FROM secu_robot WHERE jour >= %s GROUP BY site, robot ORDER BY n DESC" % neuf):
                        robots.setdefault(r["site"], [])
                        if len(robots[r["site"]]) < 3:
                            robots[r["site"]].append({"robot": r["robot"], "n": r["n"]})
                    sauvegarde = q("SELECT wkey, value, severity FROM world_model WHERE wkey = 'sauvegarde.hors_machine'")
                    out = {
                        "jours": q("SELECT jour, SUM(sondes) s, SUM(refus) r, SUM(requetes) n, SUM(robots) b FROM secu_jour WHERE jour >= date('now','localtime','-13 days') GROUP BY jour ORDER BY jour"),
                        "heures": q("SELECT jour, heure, attaques FROM secu_heure WHERE jour >= date('now','localtime','-6 days')"),
                        "chemins": q("SELECT chemin, SUM(n) n FROM secu_chemin WHERE jour >= %s GROUP BY chemin ORDER BY n DESC LIMIT 8" % neuf),
                        "ips_n": len(ips), "ips_total": sum(r["n"] or 0 for r in ips), "ips_top10": sum(r["n"] or 0 for r in ips[:10]),
                        "attaquants": q("SELECT ip, SUM(n) n, COUNT(DISTINCT jour) jours, MIN(jour) premier, MAX(jour) dernier FROM secu_ip WHERE jour >= %s GROUP BY ip ORDER BY n DESC LIMIT 8" % neuf),
                        "sites": q("SELECT site, SUM(requetes) n, SUM(robots) b FROM secu_jour WHERE jour >= %s GROUP BY site HAVING n >= 100 ORDER BY n DESC LIMIT 8" % neuf),
                        "robots": robots,
                        "diverses": q("SELECT cle, valeur, severite FROM mesures_diverses WHERE cle LIKE 'domaine_courriel.%' OR cle LIKE 'box.%' OR cle LIKE 'tailnet.%' OR cle = 'dns_local'"),
                        "sauvegarde": sauvegarde[0] if sauvegarde else None,
                    }
                    conn.close()
                    client.sendall(json.dumps(out, default=str).encode())
                except Exception:
                    client.sendall(b"ERROR")
            elif data.startswith("GET_SERIES:"):
                # Une COURBE (16-10) : « GET_SERIES:<clé>:<jours> ». La clé est dans une liste fermée (jamais un nom de colonne venu de la requête) ;
                # au-delà de deux jours, une moyenne par dizaine de minutes : trente jours de brut ne tiennent pas dans une courbe de mille pixels.
                try:
                    _, cle, jours = (data.split(":") + ["", ""])[:3]
                    j = max(1, min(int(jours or 1), 40))
                    spec = _SERIES_AUTORISEES.get(cle)
                    if not spec:
                        client.sendall(b"ERROR")
                    else:
                        table, col, genre = spec
                        depuis = (datetime.now() - timedelta(days=j)).strftime("%Y-%m-%d")
                        conn = get_conn()
                        t = "replace(substr(ts,1,19),'T',' ')"
                        pas = "substr(%s,1,15)||'0:00'" % t if j > 2 else t
                        if genre == "compteur":
                            rows = conn.execute("SELECT %s, 1 FROM %s WHERE ts >= ? ORDER BY ts" % (t, table), (depuis,)).fetchall()
                        else:
                            rows = conn.execute("SELECT %s AS t, avg(%s) FROM %s WHERE ts >= ? GROUP BY t ORDER BY t" % (pas, col, table), (depuis,)).fetchall()
                        conn.close()
                        client.sendall(json.dumps({"series": [{"nom": cle, "points": [[r[0], r[1]] for r in rows if r[1] is not None]}]}).encode())
                except Exception:
                    client.sendall(b"ERROR")
            elif data.startswith("QUERY_WORLD:"):
                term = data.split(":", 1)[1].strip()
                try:
                    conn = get_conn()
                    like = "%" + _like_echappe(term) + "%"
                    rows = conn.execute(
                        "SELECT wkey, category, value, severity, observed_at FROM world_model "
                        "WHERE wkey LIKE ? ESCAPE '\\' OR value LIKE ? ESCAPE '\\' ORDER BY (severity='warning') DESC, wkey LIMIT 60",
                        (like, like)).fetchall()
                    conn.close()
                    client.sendall(json.dumps([dict(r) for r in rows]).encode())
                except Exception:
                    client.sendall(b"[]")
            elif data.startswith("GET_HISTORY:"):
                # L'histoire d'UNE mesure (08-10) : ses changements sur 30 jours, du plus récent au plus ancien
                wk = data.split(":", 1)[1].strip()[:200]
                try:
                    conn = get_conn()
                    depuis = (datetime.now() - timedelta(days=30)).isoformat()
                    rows = conn.execute("SELECT ts, change_type, old_value, new_value, severity FROM changelog "
                                        "WHERE entity_name = ? AND ts >= ? ORDER BY id DESC LIMIT 300", (wk, depuis)).fetchall()
                    conn.close()
                    client.sendall(json.dumps([dict(r) for r in rows]).encode())
                except Exception:
                    client.sendall(b"[]")
            elif data == "GET_DAEMON":
                client.sendall(json.dumps(etat_du_demon()).encode())
            elif data == "GET_CORRELATIONS":
                try:
                    conn = get_conn()
                    rows = conn.execute("SELECT ts, entite, alerte, causes FROM correlations ORDER BY id DESC LIMIT 30").fetchall()
                    conn.close()
                    client.sendall(json.dumps([dict(r) for r in rows]).encode())
                except Exception:
                    client.sendall(b"[]")
            elif data == "GET_CHANGES" or data.startswith("GET_CHANGES:"):
                since = data.split(":", 1)[1].strip() if ":" in data else ""
                try:
                    conn = get_conn()
                    if since:
                        rows = conn.execute(
                            "SELECT ts, entity_type, entity_name, change_type, old_value, new_value, severity "
                            "FROM changelog WHERE ts >= ? ORDER BY id DESC LIMIT 500", (since,)).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT ts, entity_type, entity_name, change_type, old_value, new_value, severity "
                            "FROM changelog ORDER BY id DESC LIMIT 50").fetchall()
                    conn.close()
                    client.sendall(json.dumps([dict(r) for r in rows]).encode())
                except Exception:
                    client.sendall(b"[]")
            else:
                client.sendall(b"ERROR")
        except Exception as e:
            print(f"[SOCKET] Erreur: {e}")
        finally:
            try:
                client.close()
            except Exception:
                pass

    def start(self):
        try:     # un socket orphelin (collecteur précédent tué sans nettoyage) : le serveur qui démarre le remplace
            if Path(SOCKET_PATH).exists():
                Path(SOCKET_PATH).unlink()
        except Exception:
            pass
        try:
            os.makedirs(os.path.dirname(SOCKET_PATH), mode=0o700, exist_ok=True)
            try:
                os.chmod(os.path.dirname(SOCKET_PATH), 0o700)
            except Exception:
                pass
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.bind(SOCKET_PATH)
            self.sock.listen(10)
            self.sock.settimeout(1.0)
            os.chmod(SOCKET_PATH, 0o600)   # root only : données système sensibles (serveur multi-tenant)
            _SOCKET_CREE["inode"] = os.stat(SOCKET_PATH).st_ino
            atexit.register(cleanup_socket)
            print(f"[SOCKET] Démarré sur {SOCKET_PATH}")
            self.pret.set()

            while self.running:
                try:
                    client, _ = self.sock.accept()
                    if not self._places.acquire(blocking=False):
                        try:
                            client.sendall(b"BUSY")
                        except Exception:
                            pass
                        client.close()
                        continue
                    t = threading.Thread(target=self._servir, args=(client,), daemon=True)
                    t.start()
                except socket.timeout:
                    continue
                except Exception as e:
                    if self.running:
                        print(f"[SOCKET] Erreur: {e}")
        except Exception as e:
            print(f"[SOCKET] Erreur démarrage: {e}")
            self.erreur = str(e)
            self.running = False

    def stop(self):
        self.running = False
        if self.sock:
            self.sock.close()
        cleanup_socket()


# ============================================================
# COLLECTEUR PRINCIPAL
# ============================================================
class KnowledgeCollector:
    def __init__(self):
        self.running = True
        self.last_metrics = 0
        self.last_quick   = 0
        self.last_full    = 0
        self._last_ssl    = []
        self._last_smart  = []
        self._last_sysctl = []
        self._last_dns_servers = []
        self.last_vacuum       = 0    # [EVO2] dernier run retention vacuum
        self.last_config_check = 0    # [EVO4] dernier snapshot config
        self.last_world        = 0    # [SENSORIUM] dernière construction du world model
        self.last_slow         = time.time()   # 08-10 : les relevés lents, relus toutes les 15 min
        self.last_hourly       = 0             # 08-10 : mises à jour de paquets (lent : jusqu'à 2 min), à part, toutes les heures

    # PERF[O6]: _run_parallel() — collecteurs indépendants exécutés en parallèle.
    # Avant : 25+ collecteurs séquentiels = somme de toutes les latences (subprocess, réseau).
    # Après : exécution en parallèle via ThreadPoolExecutor → latence ≈ max(latences).
    # Gain  : collecte initiale 60-120s → 8-15s selon le serveur (×5 à ×10).
    # Note  : _fp_load_params() est protégé par _fp_load_lock (double-checked locking).
    #         Les collecteurs sont I/O-bound → threads idéaux (pas de GIL penalty réel).
    @staticmethod
    def _run_parallel(tasks: list, max_workers: int = 8, periode_s: int = None, delai: int = 270) -> dict:
        """
        Exécute une liste de (table, fn) en parallèle ; retourne {table: résultat} pour les tâches RÉUSSIES seulement.
        Une tâche en échec, ou qui n'a pas fini au bout de `delai` secondes pour le lot, est notée en panne (noter_capteur) et ABSENTE du
        résultat : la table garde son dernier état au lieu de se vider (avant, un échec rendait [] et vidait failed_units).
        Le lot n'attend plus la tâche la plus lente : le pool est abandonné sans attendre (la commande bloquée a son propre délai).
        """
        results = {}
        errors = []

        def _chrono(fn):
            t0 = time.time()
            r = fn()
            return r, int((time.time() - t0) * 1000)

        executor = ThreadPoolExecutor(max_workers=max_workers)
        try:
            attente = {executor.submit(_chrono, fn): table for table, fn in tasks}
            limite = time.time() + delai
            while attente and time.time() < limite:
                finis, _ = wait(list(attente), timeout=min(5.0, max(0.1, limite - time.time())), return_when=FIRST_COMPLETED)
                _battement()
                for future in finis:
                    table = attente.pop(future)
                    try:
                        r, duree = future.result()
                        results[table] = r
                        noter_capteur(table, True, n_lignes=len(r or []), duree_ms=duree, periode_s=periode_s)
                    except Exception as e:
                        errors.append(f"{table}: {e}")
                        noter_capteur(table, False, erreur=str(e), periode_s=periode_s)
            for future, table in attente.items():
                future.cancel()
                errors.append(f"{table}: délai de {delai}s dépassé")
                noter_capteur(table, False, erreur=f"délai de {delai}s dépassé", periode_s=periode_s)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        if errors:
            print(f"[COLLECTOR] Erreurs parallèles: {'; '.join(errors)}", file=sys.stderr)
        return results

    @staticmethod
    def _sans_chute(libelle, fn):
        """Exécute fn() ; une exception est dite sur stderr, jamais fatale (la boucle principale ne s'arrête pas pour un relevé)."""
        try:
            return fn()
        except Exception as e:
            print(f"[COLLECTOR] {libelle} : {e}", file=sys.stderr)
            return None

    # ── LA VIGIE INSTANTANÉE (08-10) ─────────────────────────────────────────────────────────
    # Une clé SSH ajoutée, un sudoers modifié, un service qui tombe : vus en secondes, plus en minutes. Les
    # fichiers sensibles sont regardés toutes les 5 s (un stat, rien de plus) ; le journal système est lu en
    # continu, et une unité en échec déclenche aussitôt un relevé des services et le modèle du monde.
    _FICHIERS_SENSIBLES = ("/etc/sudoers", "/etc/passwd", "/etc/group", "/etc/ssh/sshd_config", "/root/.ssh/authorized_keys")

    def _sensibles(self) -> list:
        fichiers = list(self._FICHIERS_SENSIBLES)
        try:
            fichiers += [str(f) for f in Path("/etc/sudoers.d").iterdir()]
        except Exception:
            pass
        try:
            for l in Path("/etc/passwd").read_text().splitlines():
                p = l.split(":")
                if len(p) >= 6 and (p[2] == "0" or (p[2].isdigit() and int(p[2]) >= 1000)):
                    fichiers.append(os.path.join(p[5], ".ssh", "authorized_keys"))
        except Exception:
            pass
        return sorted(set(fichiers))

    def _vigie_fichiers(self):
        vus = {}
        while self.running:
            try:
                change = []
                for f in self._sensibles():
                    try:
                        st = os.stat(f)
                        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
                    except OSError:
                        sig = None
                    if f in vus and vus[f] != sig:
                        change.append(f)
                    vus[f] = sig
                if change:
                    print(f"[VIGIE] changement immédiat : {', '.join(change)}")
                    releve("ssh_authorized_keys", collect_ssh_authorized_keys, 900)
                    try:
                        collect_config_snapshots()
                    except Exception as e:
                        print(f"[VIGIE] dérive : {e}", file=sys.stderr)
                    build_world_model()
            except Exception as e:
                print(f"[VIGIE] fichiers : {e}", file=sys.stderr)
            time.sleep(5)

    def _vigie_journal(self):
        if not _qui("journalctl"):
            return
        import select
        motif = re.compile(r"Failed with result|entered failed state|Main process exited, code=(?:killed|dumped)|Failed to start")
        while self.running:
            p = None
            try:
                p = subprocess.Popen(["journalctl", "-f", "-n", "0", "-o", "cat", "-p", "warning"], stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, errors="replace")
                dernier = 0.0
                while self.running:
                    prets, _, _ = select.select([p.stdout], [], [], 1.0)       # le tour ne dort plus jusqu'à la prochaine ligne
                    if not prets:
                        if p.poll() is not None:
                            break
                        continue
                    ligne = p.stdout.readline()
                    if not ligne:
                        break
                    if motif.search(ligne) and time.time() - dernier > 10:
                        dernier = time.time()
                        time.sleep(2)            # laisser systemd poser l'état
                        for table, fn in (("system_services", collect_system_services), ("failed_units", collect_failed_units)):
                            releve(table, fn, 30)
                        build_world_model()
            except Exception as e:
                print(f"[VIGIE] journal : {e}", file=sys.stderr)
            finally:
                if p is not None:
                    try:
                        p.kill()
                        p.wait(timeout=5)        # sans wait, chaque relance laissait un zombie
                    except Exception:
                        pass
            time.sleep(10)

    def _relire_lents(self):
        try:
            lents = [
                ("cron_jobs",              collect_cron_jobs),
                ("ssh_authorized_keys",    collect_ssh_authorized_keys),
                ("firewall_rules",         collect_firewall_rules),
                ("vpn_connections",        collect_vpn_connections),
                ("fastpanel_users",        collect_fastpanel_users),
                ("fastpanel_php_versions", collect_fastpanel_php_versions),
                ("fastpanel_ftp_accounts", collect_fastpanel_ftp),
                ("fastpanel_dns_records",  collect_fastpanel_dns),
                ("fastpanel_crons",        collect_fastpanel_crons),
                ("backup_runs",            collect_backup_runs),
            ]
            for table, data in self._run_parallel(lents, max_workers=4, periode_s=900).items():
                save_many(table, data)
            dns, _ = collect_dns_servers()
            save_many("dns_servers", dns)
            self._last_dns_servers = dns
            redis = collect_redis_stats()
            if redis:
                save_many("redis_stats", [redis])
        except Exception as e:
            print(f"[COLLECTOR] relevés lents : {e}", file=sys.stderr)

    def run(self):
        init_all_tables()
        print("[COLLECTOR] Démarré — v6.0 OPTIMISÉ")

        socket_server = SharedMemorySocket()
        socket_thread = threading.Thread(target=socket_server.start, daemon=True, name="socket")
        socket_thread.start()
        if not socket_server.pret.wait(10):
            print("[COLLECTOR] ⚠ le socket n'écoute pas après 10 s : %s" % (socket_server.erreur or "cause inconnue"), file=sys.stderr)
        _battement()

        print("[COLLECTOR] Collecte initiale (parallèle)...")
        t0 = time.time()

        # Métriques (CPU nécessite un sleep interne, en parallèle des autres)
        _init_metrics_future = None

        # PERF[O6]: Toutes les collectes indépendantes lancées en parallèle
        init_tasks = [
            ("active_sessions",        collect_sessions_detaillees),
            ("open_ports",             collect_open_ports),
            ("web_sites",              collect_web_sites),
            ("ssl_certificates",       collect_ssl_certificates),
            ("failed_units",           collect_failed_units),
            ("fail2ban_banned_ips",    collect_fail2ban_banned),
            ("tailscale_peers",        collect_tailscale_peers),
            ("oom_events",             collect_oom_events),
            ("docker_containers",      collect_docker_containers),
            ("rclone_remotes",         collect_rclone_remotes),
            ("fastpanel_users",        collect_fastpanel_users),
            ("fastpanel_domains",      collect_fastpanel_domains),
            ("fastpanel_php_versions", collect_fastpanel_php_versions),
            ("fastpanel_databases",    collect_fastpanel_databases),
            ("fastpanel_mail_accounts",collect_fastpanel_mail),
            ("fastpanel_ftp_accounts", collect_fastpanel_ftp),
            ("fastpanel_backups",      collect_fastpanel_backups),
            ("fastpanel_dns_records",  collect_fastpanel_dns),
            ("fastpanel_crons",        collect_fastpanel_crons),
            ("fastpanel_services",     collect_fastpanel_services),
            ("phpfpm_pools",           collect_phpfpm_pools),
            ("sysctl_security",        collect_sysctl_security),
            ("disk_smart",             collect_disk_smart),
            ("vpn_connections",        collect_vpn_connections),
            ("cron_jobs",              collect_cron_jobs),
            ("ssh_authorized_keys",    collect_ssh_authorized_keys),
            ("firewall_rules",         collect_firewall_rules),
            ("network_hosts",          collect_network_hosts),
            ("system_services",        collect_system_services),
            ("cassandra_config",       collect_cassandra_config),
            ("logiciels",              collect_installed_software),
            ("system_state",           collect_system_state),
            ("system_mounts",          collect_mounts),
            ("storage_health",         collect_storage_health),
            ("interfaces",             collect_interfaces),
            ("hardware_state",         collect_hardware_complet),
            ("backups_state",          collect_backups),
            ("reverse_proxies",        collect_reverse_proxies),
            ("ssh_logins",             collect_ssh_logins),
        ]

        # Métriques en parallèle aussi (le sleep(0.3) de get_cpu sera chevauchant)
        with ThreadPoolExecutor(max_workers=1) as m_exec:
            metrics_future = m_exec.submit(collect_metrics)
            collected = self._run_parallel(init_tasks, max_workers=8, periode_s=300)
            try:
                _init_metrics = metrics_future.result(timeout=15)
            except Exception as _e:
                print(f"[COLLECTOR] métriques initiales : {_e}", file=sys.stderr)
                _init_metrics = None

        # Sauvegarde séquentielle (SQLite WAL gère la concurrence en lecture)
        if _init_metrics:
            save_metrics(_init_metrics)
        for table, data in collected.items():
            save_many(table, data)

        try:
            # Stats FP (après les autres car dépend de _fp_available())
            if _fp_available():
                _fp_srv  = collect_fp_server_stat(24)
                _fp_proc = collect_fp_process_stat(1)
                _fp_disk = collect_fp_disk_stat(24)
                _fp_net  = collect_fp_net_stat(24)
                save_fp_stats(_fp_srv, _fp_proc, _fp_disk, _fp_net)

            # DNS (retourne un tuple)
            dns_servers, _ = collect_dns_servers()
            save_many("dns_servers", dns_servers)
            self._last_dns_servers = dns_servers
            self._last_sysctl = collected.get("sysctl_security", [])

            # Redis
            redis = collect_redis_stats()
            if redis:
                save_many("redis_stats", [redis])

            # Backup
            save_many("backup_runs", collect_backup_runs())

            # Health score — réutilise les données déjà collectées
            _init_ssl  = collected.get("ssl_certificates", [])
            _init_oom  = collected.get("oom_events", [])
            _init_fail = collected.get("failed_units", [])
            health = compute_health_score(
                # Le processeur du démarrage est celui du collecteur qui démarre : il ne dit rien de la machine.
                dict(_init_metrics or {}, cpu_pct=0), _init_ssl, {}, [], [], [], [],
                sum(1 for e in _init_oom if e.get("recent")), len(_init_fail)
            )
            save_health_score(health)

        except Exception as _e:
            print(f"[COLLECTOR] collecte initiale (suite) : {_e}", file=sys.stderr)

        # [SENSORIUM] Première construction du modèle du monde, prêt dès le démarrage
        try:
            build_world_model()
        except Exception as _we:
            print(f"[WORLD] build initial: {_we}", file=sys.stderr)

        elapsed = round(time.time() - t0, 1)
        print(f"[COLLECTOR] ✅ PRÊT en {elapsed}s — Socket: {SOCKET_PATH}")
        threading.Thread(target=self._vigie_fichiers, daemon=True, name="vigie-fichiers").start()
        threading.Thread(target=self._vigie_journal, daemon=True, name="vigie-journal").start()

        try:
            muet_depuis = None
            while self.running:
                now = time.time()
                _battement()
                # LE SOCKET EST VEILLÉ. Un socket mort laissait le collecteur collecter dans le vide (Cassandra lisait « collecteur
                # muet » sans que rien ne le dise) : au bout de 20 s, le processus s'arrête et systemd le relance (Restart=on-failure),
                # ce qui rejoue aussi l'ouverture du socket au groupe du noyau (ExecStartPost).
                if not socket_thread.is_alive() or not socket_server.running or not _socket_intact():
                    muet_depuis = muet_depuis or now
                    if now - muet_depuis > _SOCKET_MORT_APRES:
                        raise RuntimeError("le socket du collecteur est mort (%s) : arrêt pour que systemd le relance" % (socket_server.erreur or "fichier absent ou remplacé"))
                else:
                    muet_depuis = None
                try:
                    # Une chute dans un relevé ne tue plus le collecteur (et ses horloges sont posées AVANT le travail : un relevé qui
                    # échoue attend sa période au lieu de se relancer chaque seconde).
                    # LA BASE TOUTES LES 30 S (15-09). Écrite toutes les 5 s, elle ne servait aucun
                    # lecteur : le direct passe par le socket (GET_METRICS mesure à la demande), les
                    # autres prennent la dernière ligne. 21,6 Mo pour 7 jours au lieu de 122.
                    if now - self.last_metrics >= 30:
                        try:
                            save_metrics(collect_metrics())
                            noter_capteur("metrics_realtime", True, n_lignes=1, periode_s=30)
                        except Exception as _me:
                            noter_capteur("metrics_realtime", False, erreur=str(_me), periode_s=30)
                        self.last_metrics = now

                    # [SENSORIUM] Reconstruit le modèle du monde (état grounded) toutes les 30s
                    if now - self.last_world >= 30:
                        threading.Thread(target=build_world_model, daemon=True).start()
                        self.last_world = now

                    # [EVO2] Rétention vacuum — toutes les heures (thread daemon)
                    if now - self.last_vacuum >= 3600:
                        threading.Thread(target=run_retention_vacuum, daemon=True).start()
                        self.last_vacuum = now

                    if now - self.last_quick >= 30:
                        self.last_quick = now
                        _t_rapide = time.monotonic()
                        _PASSES["rapide"]["en_cours"] = True
                        quick_tasks = [
                            ("system_services", collect_system_services),
                            ("interfaces",      collect_interfaces),
                            ("active_sessions", collect_sessions_detaillees),
                            ("open_ports",      collect_open_ports),
                            ("network_hosts",   collect_network_hosts),
                            ("fail2ban_banned_ips", collect_fail2ban_banned),
                            ("tailscale_peers", collect_tailscale_peers),
                        ]
                        for table, data in self._run_parallel(quick_tasks, max_workers=5, periode_s=30, delai=60).items():
                            save_many(table, data)
                        _noter_passe("rapide", _t_rapide)

                    if now - self.last_full >= 300:
                        self.last_full = now
                        _t_complete = time.monotonic()
                        _PASSES["complete"]["en_cours"] = True
                        full_tasks = [
                            ("web_sites",              collect_web_sites),
                            ("cms_sites",              collect_cms_sites),
                            ("ssl_certificates",       collect_ssl_certificates),
                            ("failed_units",           collect_failed_units),
                            ("oom_events",             collect_oom_events),
                            ("docker_containers",      collect_docker_containers),
                            ("rclone_remotes",         collect_rclone_remotes),
                            ("fastpanel_domains",      collect_fastpanel_domains),
                            ("fastpanel_databases",    collect_fastpanel_databases),
                            ("fastpanel_mail_accounts",collect_fastpanel_mail),
                            ("fastpanel_backups",      collect_fastpanel_backups),
                            ("fastpanel_services",     collect_fastpanel_services),
                            ("phpfpm_pools",           collect_phpfpm_pools),
                            ("sysctl_security",        collect_sysctl_security),
                            ("disk_smart",             collect_disk_smart),
                            ("config_snapshots",       collect_config_snapshots),  # [EVO4]
                            ("cassandra_config",       collect_cassandra_config),
                            ("system_state",           collect_system_state),
                            ("system_mounts",          collect_mounts),
                            ("storage_health",         collect_storage_health),
                            ("hardware_state",         collect_hardware_complet),
                            ("backups_state",          collect_backups),
                            ("controles",              collect_controles),
                            ("mesures_diverses",       collect_mesures_diverses),
                            ("exposition",             collect_exposition),
                            ("firewall_rules",         collect_firewall_rules),
                            ("ssh_authorized_keys",    collect_ssh_authorized_keys),
                            ("reverse_proxies",        collect_reverse_proxies),
                            ("ssh_logins",             collect_ssh_logins),
                        ]
                        full_results = self._run_parallel(full_tasks, max_workers=8, periode_s=300)
                        for table, data in full_results.items():
                            save_many(table, data)

                        if _fp_available():
                            save_fp_stats(
                                collect_fp_server_stat(24),
                                collect_fp_process_stat(1),
                                collect_fp_disk_stat(24),
                                collect_fp_net_stat(24),
                            )

                        self._last_ssl   = full_results.get("ssl_certificates", [])
                        self._last_smart = full_results.get("disk_smart", [])
                        self._last_sysctl = full_results.get("sysctl_security", []) or self._last_sysctl
                        try:
                            noter_historiques(full_results.get("system_mounts", []))
                        except Exception as _he:
                            print(f"[PROJECTION] historiques : {_he}", file=sys.stderr)
                        releve("projections", calculer_projections, 300)
                        releve("paquets_mouvements", lambda: [None] * collect_paquets_mouvements(), 300, enregistrer=False)
                        _oom_now   = full_results.get("oom_events", [])
                        _fail_now  = full_results.get("failed_units", [])
                        _met_now   = collect_metrics()
                        health = compute_health_score(
                            _met_now, self._last_ssl, {}, [],
                            self._last_smart, self._last_sysctl, self._last_dns_servers,
                            sum(1 for e in _oom_now if e.get("recent")), len(_fail_now)
                        )
                        save_health_score(health)
                        _noter_passe("complete", _t_complete)
                        try:
                            collect_log_errors()
                        except Exception as _le:
                            print(f"[LOG-ERRORS] {_le}", file=sys.stderr)

                    # 08-10 : CE QUI N'ÉTAIT LU QU'AU DÉMARRAGE. Clés SSH, règles du pare-feu, crons, comptes et DNS de
                    # FastPanel restaient figés jusqu'au prochain redémarrage du collecteur : une clé SSH ajoutée
                    # ce matin n'existait pas pour le sensorium. Relus toutes les 15 minutes.
                    if now - self.last_slow >= 900:
                        threading.Thread(target=self._relire_lents, daemon=True).start()
                        self.last_slow = now
                    if now - self.last_hourly >= 3600:
                        threading.Thread(target=lambda: releve("apt_updates", collect_apt_updates, 3600), daemon=True).start()
                        threading.Thread(target=lambda: releve("logiciels", collect_installed_software, 3600), daemon=True).start()
                        threading.Thread(target=_verifier_maj_images, daemon=True).start()        # une fois par jour au plus par image : la passe horaire ne fait que le rappeler
                        self.last_hourly = now

                except Exception as _ce:
                    print(f"[COLLECTOR] cycle : {_ce}", file=sys.stderr)
                time.sleep(1)

        except KeyboardInterrupt:
            print("\n[COLLECTOR] Arrêt demandé")
        finally:
            socket_server.stop()
            print("[COLLECTOR] Arrêté")


# ============================================================
# DÉMARRAGE
# ============================================================
if __name__ == "__main__":
    # SELFTEST : exécution isolée par _self_selftest() de l'agent. Si le module
    # s'importe sans crash, on sort proprement sans démarrer le collecteur.
    if os.environ.get("CASSANDRA_SELFTEST") == "1":
        print("SELFTEST_OK")
        sys.exit(0)

    # 08-10 : la sortie va dans un fichier (StandardOutput=append:…) ; mise en tampon par blocs, le journal
    # du collecteur n'avait rien reçu depuis le 3 octobre alors que le collecteur tournait.
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass

    print("=" * 70)
    print("CASSANDRA — Knowledge Collector v6.0 OPTIMISÉ")
    print(f"DB: {DB_PATH}")
    print(f"SOCKET: {SOCKET_PATH}")
    print("=" * 70)
    print("Optimisations actives:")
    print("  [O1] lru_cache sur _fp_available() — 0 syscall répété")
    print("  [O2] /proc/meminfo lu 1× par cycle (RAM + SWAP partagés)")
    print("  [O3] save_many() → executemany() batch + BEGIN vs EXCLUSIVE")
    print("  [O4] collect_sysctl → 1 appel sysctl batch (10 params)")
    print("  [O5] detect_diff → 1 transaction pour N changements")
    print("  [O6] Collecte initiale et full en ThreadPoolExecutor (×5-10)")
    print("=" * 70)

    collector = KnowledgeCollector()
    try:
        collector.run()
    except Exception as e:
        print(f"[COLLECTOR] Erreur fatale: {e}")
        sys.exit(1)
# ▲▲▲ FIN BORNE CN ▲▲▲

# ═══ EXPLICATIF CN / EC ═══════════════════════════════════════════════════════
# CN : tout ce fichier est du nexus : get_conn, init_all_tables, run_cmd, _read_meminfo, get_cpu, get_ram, get_swap, get_disk …
# EC : néant (aucun point d'évolution déclaré pour l'instant)
# LIEN : à compléter (contrat, fichiers voisins)
