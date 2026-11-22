# ══════════════════════════════════════════════════════════════════════════════
# TITRE      : Bancs du courriel et du webhook des canaux
# LICENCE    : AGPL-3.0
# AUTEUR     : Atek Drisse
# GIT        : github.com/Marplestrange
# MAIL       : marplestrange@cassandra.center
# MODULE     : tests
# ZONE       : CN
# VERSION CN : 0.1.0  #460690
# VERSION EC : néant
# EC LIÉES   : néant
# RÔLE       : Bancs du courriel et du webhook : une notification sort de la maison par le serveur d'envoi de l'instance ou par le webhook de la machine.
# MÉTHODE    : les vrais modules ; un faux SMTP (smtplib.SMTP remplacé) et un vrai petit serveur HTTP local pour le webhook ; l'heure est décalée
# ══════════════════════════════════════════════════════════════════════════════
# ▼▼▼ BORNE CN version=0.1.0 empreinte=460690 ▼▼▼
"""Bancs du courriel et du webhook : ce qui sort, ce qui ne sort pas, et ce qui se dit quand ça échoue."""
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from CN_test_canaux_livraison import Monde, CHEF, BEA, ZOE            # noqa: E402


class FauxSMTP:
    envoyes = []
    refus = False

    def __init__(self, hote, port, timeout=0):
        self.hote, self.port = hote, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        pass

    def login(self, i, m):
        pass

    def send_message(self, msg, from_addr=None, to_addrs=None):
        if FauxSMTP.refus:
            raise OSError("serveur indisponible")
        FauxSMTP.envoyes.append({"a": list(to_addrs or []), "de": from_addr, "sujet": msg["Subject"], "texte": msg.get_content()})


class Faux(Monde):
    def setUp(self):
        super().setUp()
        FauxSMTP.envoyes, FauxSMTP.refus = [], False
        p = mock.patch("smtplib.SMTP", FauxSMTP)
        p.start()
        self.addCleanup(p.stop)
        self.posts, self.reponse = [], [200]
        faux = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                faux.posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode()))
                self.send_response(faux.reponse[0])
                self.end_headers()

            def log_message(self, *a):
                pass

        self.http = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.url = "http://127.0.0.1:%d/hook" % self.http.server_port

    def smtp(self):
        self.n.reglages.poser("canaux.canaux_smtp_hote", "127.0.0.1")
        self.n.reglages.poser("canaux.canaux_smtp_expediteur", "cassandra@exemple.test")

    def webhook(self, modele=""):
        self.s("notifications.webhook_ecrire", compte=CHEF, url=self.url, actif=True, modele=modele)
        self.s("notifications.politique_ecrire", compte=CHEF, niveau="critique", canaux=["cloche", "webhook"], machine=True)


class Courriel(Faux):
    def test_une_panne_critique_part_par_courriel_a_l_adresse_du_compte(self):
        self.smtp()
        self.constat()
        self.passe()
        self.assertEqual(len(FauxSMTP.envoyes), 1)
        m = FauxSMTP.envoyes[0]
        self.assertEqual((m["a"], m["de"]), ([BEA], "cassandra@exemple.test"))
        self.assertEqual(m["sujet"], "[Critique] exemple.test ne répond plus")
        self.assertIn("trois mesures ratées de suite", m["texte"])
        self.assertIn(("mail", "livree"), [(x["canal"], x["etat"]) for x in self.file()])

    def test_sans_serveur_d_envoi_rien_ne_part_et_l_ecran_le_dit(self):
        self.constat()
        self.passe()
        self.assertEqual(FauxSMTP.envoyes, [])
        self.assertNotIn("mail", [x["canal"] for x in self.file()])
        p = self.s("notifications.politique")["canaux"]
        self.assertFalse(p["mail"]["declare"])
        self.assertIn("serveur d'envoi", p["mail"]["detail"])

    def test_un_refus_du_serveur_se_retente_puis_se_dit(self):
        self.smtp()
        FauxSMTP.refus = True
        self.constat()
        self.passe()
        l = [x for x in self.file() if x["canal"] == "mail"][0]
        self.assertEqual((l["etat"], l["tentatives"]), ("attente", 1))
        self.assertIn("indisponible", l["motif"])
        self.avance += 61
        self.passe()
        self.avance += 301
        self.passe()
        l = [x for x in self.file() if x["canal"] == "mail"][0]
        self.assertEqual((l["etat"], l["tentatives"]), ("echec", 3))
        self.assertEqual(len([e for e in self.evts("livraison.echouee") if e["donnees"]["canal"] == "mail"]), 1)

    def test_l_essai_du_courriel_passe_par_le_vrai_chemin(self):
        z = self.s("notifications.essai", compte=ZOE, canal="mail")
        self.assertFalse(z["ok"])                                           # pas de serveur d'envoi : on ne prétend pas avoir envoyé
        self.smtp()
        r = self.s("notifications.essai", canal="mail")
        self.assertTrue(r["ok"])
        self.passe()
        self.assertEqual([m["a"] for m in FauxSMTP.envoyes], [[BEA]])
        self.assertIn("Essai", FauxSMTP.envoyes[0]["sujet"])
        self.assertTrue(self.s("notifications.politique")["canaux"]["essais"]["mail"]["ok"])

    def test_la_porte_n_est_ouverte_qu_au_moteur(self):
        self.smtp()
        a = {"compte": BEA, "sujet": "x", "texte": "bonjour"}
        self.assertEqual(self.ex("canaux.porter_courriel", **a)["statut"], "refuse")
        r = self.ex("canaux.porter_courriel", acteur="cassandra", **a)
        self.assertEqual((r["statut"], r["resultat"]["ok"], r["resultat"]["cause"]), ("faite", False, "reserve"))
        self.assertEqual(FauxSMTP.envoyes, [])


class Webhook(Faux):
    def test_une_notification_part_une_seule_fois_au_webhook(self):
        self.webhook()
        self.s("notifications.emettre", compte=CHEF, titre="Un mot", source="essai_banc", niveau="critique", dest=[BEA, CHEF])
        self.passe()
        self.assertEqual(len(self.posts), 1)                                # deux destinataires, un seul point d'arrivée
        self.assertIn("Critique — Un mot", self.posts[0]["text"])
        self.assertEqual((self.posts[0]["niveau"], self.posts[0]["source"]), ("critique", "essai_banc"))
        self.assertIn(("webhook", "livree"), [(x["canal"], x["etat"]) for x in self.file()])
        self.passe()
        self.assertEqual(len(self.posts), 1)                                # et pas deux fois

    def test_le_modele_de_l_administrateur_forme_le_corps(self):
        self.webhook(modele='{"content": "{niveau}: {titre} \\"{source}\\""}')
        self.s("notifications.emettre", compte=CHEF, titre="Panne", source="sites", niveau="critique", dest=[CHEF])
        self.passe()
        self.assertEqual(self.posts, [{"content": 'critique: Panne "sites"'}])

    def test_un_refus_du_webhook_se_retente_puis_se_dit(self):
        self.webhook()
        self.reponse[0] = 500
        self.s("notifications.emettre", compte=CHEF, titre="Un mot", source="essai_banc", niveau="critique", dest=[CHEF])
        self.passe()
        l = [x for x in self.file() if x["canal"] == "webhook"][0]
        self.assertEqual((l["etat"], l["tentatives"]), ("attente", 1))
        self.assertIn("500", l["motif"])
        self.reponse[0] = 200
        self.avance += 61
        self.passe()
        self.assertEqual([x["etat"] for x in self.file() if x["canal"] == "webhook"], ["livree"])

    def test_l_adresse_ne_sort_ni_vers_un_compte_ni_dans_un_resultat_d_acte(self):
        self.webhook()
        self.assertNotEqual(self.ex("notifications.webhook_adresse", compte=CHEF)["statut"], "faite")      # un compte, même administrateur : la lecture se refuse
        r = self.ex("canaux.porter_webhook", acteur="cassandra", texte="x")
        self.assertEqual((r["statut"], r["resultat"]["ok"], r["resultat"]["cause"]), ("faite", False, "reserve"))
        self.assertEqual(self.posts, [])
        self.s("notifications.emettre", compte=CHEF, titre="Un mot", source="essai_banc", niveau="critique", dest=[CHEF])
        self.passe()
        for e in self.evts("capacite.demandee"):
            if e["objet_id"] != "notifications.webhook_ecrire":              # seul l'administrateur qui la pose la donne en argument
                self.assertNotIn(self.url, json.dumps(e, default=str))      # ni la porte ni la lecture ne l'ont journalisée

    def test_l_essai_du_webhook_est_reserve_a_l_administrateur_et_dit_la_verite(self):
        r = self.s("notifications.essai", compte=CHEF, canal="webhook")
        self.assertFalse(r["ok"])                                           # aucune adresse : rien n'est parti
        self.assertEqual(self.ex("notifications.essai", compte=BEA, canal="webhook")["statut"], "echec")
        self.webhook()
        r = self.s("notifications.essai", compte=CHEF, canal="webhook")
        self.assertTrue(r["ok"])
        self.passe()
        self.assertEqual(len(self.posts), 1)
        self.assertIn("Essai", self.posts[0]["text"])


if __name__ == "__main__":
    unittest.main()
# ▲▲▲ FIN BORNE CN ▲▲▲

# ═══ EXPLICATIF CN / EC ═══════════════════════════════════════════════════════
# CN : tout ce fichier est du nexus : FauxSMTP, Faux, Courriel, Webhook
# EC : néant (aucun point d'évolution déclaré pour l'instant)
# LIEN : à compléter (contrat, fichiers voisins)
