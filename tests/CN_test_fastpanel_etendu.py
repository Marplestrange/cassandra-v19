# ══════════════════════════════════════════════════════════════════════════════
# TITRE      : Les lectures étendues du panneau FastPanel
# LICENCE    : AGPL-3.0
# AUTEUR     : Atek Drisse
# GIT        : github.com/Marplestrange
# MAIL       : marplestrange@cassandra.center
# MODULE     : tests
# ZONE       : CN
# VERSION CN : 0.1.0  #e4c451
# VERSION EC : néant
# EC LIÉES   : néant
# RÔLE       : Les lectures étendues du panneau FastPanel : backends, jetons d'API, notifications, courrier sortant, limites, comptes avancés, alias, tâches, journal. Une base FastPanel miniature au schéma réel ; chaque lecture est jouée par le noyau, et 
# MÉTHODE    : à compléter par l'auteur (comment le fichier s'y prend)
# ══════════════════════════════════════════════════════════════════════════════
# ▼▼▼ BORNE CN version=0.1.0 empreinte=e4c451 ▼▼▼
"""Les lectures étendues du panneau FastPanel : backends, jetons d'API, notifications, courrier sortant, limites, comptes avancés, alias, tâches, journal.
Une base FastPanel miniature au schéma réel ; chaque lecture est jouée par le noyau, et AUCUN secret (jeton, hachage, webhook, mot de passe, valeur d'environnement) ne doit sortir."""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))

from tests.CN_test_fastpanel import Base  # noqa: E402

SECRETS = ("HASHSECRET", "TOKENSECRET", "WEBHOOKSECRET", "RESTORETOKEN", "PASSWD", "CRYPTED", "SALTSECRET", "hunter2", "HUNTER2", "mdp@", "s3cr3t", "token=abc")


def il_y_a(jours, heures=0):
    return (datetime.now() - timedelta(days=jours, hours=heures)).strftime("%Y-%m-%d %H:%M:%S")


def dans(jours):
    return (datetime.now() + timedelta(days=jours)).strftime("%Y-%m-%d %H:%M:%S")


class Etendu(Base):
    def setUp(self):
        super().setUp()
        c = sqlite3.connect(self.db)
        c.executescript("""
        ALTER TABLE website_backends ADD COLUMN exec_start TEXT;
        ALTER TABLE website_backends ADD COLUMN environment TEXT;
        ALTER TABLE website_backends ADD COLUMN app_type TEXT;
        ALTER TABLE website_backends ADD COLUMN process_type TEXT;
        ALTER TABLE website_backends ADD COLUMN port INTEGER;
        ALTER TABLE website_backends ADD COLUMN addr TEXT;
        CREATE TABLE site_upstream_target(id INTEGER, backend_id INTEGER, type TEXT, address TEXT);
        CREATE TABLE api_tokens(id INTEGER, name TEXT, user_id INTEGER, hash TEXT, scopes TEXT, "constraint" TEXT, expire_at TEXT);
        CREATE TABLE channels(id INTEGER, name TEXT, enabled INT, type TEXT, webhook_url TEXT, token TEXT, chat_id TEXT, bot_name TEXT, notify_problem_interval TEXT, problem_period_minutes INT, notify_on_recovery INT);
        CREATE TABLE channel_triggers(id INTEGER, type TEXT, target TEXT, notification_enabled INT, threshold INT, channel_id INT, problem_active INT, last_notification_sent_at TEXT);
        CREATE TABLE outbound_message(ts TEXT, from_domain TEXT, bytes INT, spam_score REAL);
        CREATE TABLE outbound_rcpt_final(rcpt_domain TEXT, final_status TEXT, final_ts TEXT, smtp_code TEXT);
        CREATE TABLE limits(id INTEGER, owner_id INT, template_id INT, users INT, sites INT, databases INT, dns_domains INT, email_domains INT, ftp_accounts INT, sftp_accounts INT);
        CREATE TABLE limits_template(id INTEGER, name TEXT, users INT, sites INT, databases INT, dns_domains INT, email_domains INT, ftp_accounts INT, sftp_accounts INT, type TEXT, is_default INT);
        CREATE TABLE advanced_user(id INTEGER, email TEXT, restore_token TEXT, password TEXT, crypted_password TEXT, salt TEXT, roles TEXT, created_at TEXT);
        CREATE TABLE advanced_user_permissions(id INTEGER, user_id INT, grant_databases INT, grant_files INT, grarnt_jobs INT, grant_ftp INT, virtualHost_id INT);
        CREATE TABLE aliases(id INTEGER, box_id INT, address TEXT, login TEXT);
        CREATE TABLE redirect(id INTEGER, box_id INT, redirect_to TEXT);
        CREATE TABLE task(id INTEGER, owner_id INT, vhost_id INT, minute TEXT, hour TEXT, day_of_month TEXT, month TEXT, day_of_week TEXT, command TEXT, enabled INT, commentss TEXT, createdAt TEXT);
        CREATE TABLE queue_event(id INTEGER, name TEXT, type TEXT, action TEXT, owner TEXT, status TEXT, ip TEXT, description TEXT, created_at TEXT);
        """)
        c.execute("INSERT INTO website_backends(id, frontend_id, handler, handler_version, main, type, exec_start, environment, app_type, process_type, port, addr) VALUES "
                  "(9, 1, 'node', '20', 0, 'reverse_proxy', 'node server.js --password=hunter2', '{\"PORT\":\"3000\",\"DB_PASSWORD\":\"s3cr3t\"}', 'express', 'pm2', 3000, '127.0.0.1')")
        c.execute("INSERT INTO site_upstream_target VALUES (1, 9, 'http', '127.0.0.1:3000')")
        c.executemany("INSERT INTO api_tokens VALUES (?,?,?,?,?,?,?)", [(1, "ci", 1, "HASHSECRET", "all", "10.0.0.0/8", dans(30)), (2, "vieux", 2, "HASHSECRET", "read", "", il_y_a(10)), (3, "sans", 1, "HASHSECRET", "all", "", "")])
        c.execute("INSERT INTO channels VALUES (1, 'Telegram', 1, 'telegram', 'https://hooks/WEBHOOKSECRET', 'TOKENSECRET', '12345', 'mon_bot', '1h', 10, 1)")
        c.execute("INSERT INTO channel_triggers VALUES (1, 'disk', '/', 1, 90, 1, 0, ?)", (il_y_a(2),))
        c.executemany("INSERT INTO outbound_message VALUES (?,?,?,?)", [(il_y_a(1), "exemple.fr", 2097152, 1.5), (il_y_a(2), "exemple.fr", 1048576, 7.5), (il_y_a(60), "vieux.fr", 5, 9)])
        c.executemany("INSERT INTO outbound_rcpt_final VALUES (?,?,?,?)", [("gmail.com", "delivered", il_y_a(1), ""), ("free.fr", "bounced", il_y_a(1), "550"), ("o.fr", "bounced", il_y_a(60), "550")])
        c.execute("INSERT INTO limits VALUES (1, 1, 1, 5, 10, 20, 5, 5, 3, 3)")
        c.execute("INSERT INTO limits_template VALUES (1, 'Standard', 5, 10, 20, 5, 5, 3, 3, 'user', 1)")
        c.execute("INSERT INTO advanced_user VALUES (1, 'dev@exemple.fr', 'RESTORETOKEN', 'PASSWD', 'CRYPTED', 'SALTSECRET', 'ROLE_ADV', '2026-05-01 00:00:00')")
        c.execute("INSERT INTO advanced_user_permissions VALUES (1, 1, 1, 1, 0, 1, 1)")
        c.execute("INSERT INTO aliases VALUES (1, 1, 'info@exemple.fr', 'info')")
        c.execute("INSERT INTO redirect VALUES (1, 1, 'perso@gmail.com')")
        c.execute("INSERT INTO task VALUES (1, 1, 1, '0', '3', '*', '*', '*', 'mysqldump -u root -pHUNTER2 base && curl https://user:mdp@hote.fr/x?token=abc', 1, 'sauvegarde', '2026-06-01 00:00:00')")
        c.executemany("INSERT INTO queue_event VALUES (?,?,?,?,?,?,?,?,?)", [(1, "site", "create", "add", "alice", "done", "1.2.3.4", "Création", il_y_a(3)), (2, "db", "create", "add", "bob", "done", "1.2.3.5", "x", il_y_a(1))])
        c.commit()
        c.close()
        self.noyau()

    def ok(self, cap, **args):
        r = self.lire(cap, **args)
        self.assertEqual(r["statut"], "faite", r)
        self.assertFalse([s for s in SECRETS if s in json.dumps(r, ensure_ascii=False)], "un secret est sorti de « %s »" % cap)
        return r["resultat"]

    def test_un_backend_node_se_lit_sans_ses_secrets(self):
        b = {x["id"]: x for x in self.ok("backends")}
        n = b[9]
        self.assertEqual((n["famille"], n["site"], n["application"], n["processus"], n["adresse"]), ("node", "ok.exemple.fr", "express", "pm2", "127.0.0.1:3000"))
        self.assertEqual(n["variables"], ["DB_PASSWORD", "PORT"])               # les noms, jamais les valeurs
        self.assertIn("--password=***", n["commande"])
        self.assertEqual(n["cibles"], [{"type": "http", "adresse": "127.0.0.1:3000"}])
        self.assertEqual(b[1]["famille"], "php")

    def test_les_jetons_d_api_disent_l_echeance_mais_jamais_le_jeton(self):
        j = {x["nom"]: x for x in self.ok("jetons_api")}
        self.assertEqual((j["ci"]["etat"], j["ci"]["compte"], j["ci"]["restriction"]), ("valide", "alice", "10.0.0.0/8"))
        self.assertEqual((j["vieux"]["etat"], j["sans"]["etat"]), ("expire", "sans_echeance"))

    def test_les_notifications_du_panneau_disent_ce_qui_est_renseigne_pas_sa_valeur(self):
        n = self.ok("notifications_panneau")
        self.assertEqual(n["canaux"][0]["configure"], {"webhook": True, "jeton": True, "conversation": True})
        self.assertEqual((n["declencheurs"][0]["type"], n["declencheurs"][0]["seuil"], n["declencheurs"][0]["canal"]), ("disk", 90, 1))

    def test_le_courrier_sortant_compte_la_fenetre_demandee(self):
        c = self.ok("courrier_sortant", jours=7)
        self.assertEqual((c["messages"], c["domaines"], c["mo"], c["spam_max"]), (2, 1, 3.0, 7.5))
        self.assertEqual((c["livres"], c["echecs"]), (1, 1))
        self.assertEqual(c["erreurs"], [{"domaine": "free.fr", "code": "550", "nombre": 1}])
        self.assertEqual(self.ok("courrier_sortant", jours=90)["messages"], 3)                    # la fenêtre large retrouve le vieux message

    def test_limites_comptes_avances_alias_taches_journal(self):
        l = self.ok("limites")
        self.assertEqual((l["comptes"][0]["compte"], l["comptes"][0]["sites"], l["comptes"][0]["modele"], l["modeles"][0]["par_defaut"]), ("alice", 10, "Standard", True))
        a = self.ok("comptes_avances")[0]
        self.assertEqual((a["courriel"], a["acces"][0]["site"], a["acces"][0]["droits"]), ("dev@exemple.fr", "ok.exemple.fr", ["bases", "fichiers", "ftp"]))
        al = self.ok("alias_mail")
        self.assertEqual((al["alias"][0]["alias"], al["alias"][0]["boite"], al["redirections"][0]["vers"]), ("info@exemple.fr", "contact@exemple.fr", "perso@gmail.com"))
        t = self.ok("taches")[0]
        self.assertEqual((t["planification"], t["compte"], t["site"]), ("0 3 * * *", "alice", "ok.exemple.fr"))
        self.assertIn("-p***", t["commande"])
        j = self.ok("journal_panneau", limite=1)
        self.assertEqual([x["id"] for x in j], [2])                                               # les plus récentes d'abord, bornées

    def test_une_table_absente_est_dite_pas_lue_comme_un_parc_vide(self):
        c = sqlite3.connect(self.db)
        c.execute("DROP TABLE channels")
        c.commit()
        c.close()
        r = self.lire("notifications_panneau")
        self.assertEqual(r["statut"], "echec")
        self.assertIn("n'existe pas", json.dumps(r, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
# ▲▲▲ FIN BORNE CN ▲▲▲

# ═══ EXPLICATIF CN / EC ═══════════════════════════════════════════════════════
# CN : tout ce fichier est du nexus : il_y_a, dans, Etendu
# EC : néant (aucun point d'évolution déclaré pour l'instant)
# LIEN : à compléter (contrat, fichiers voisins)
