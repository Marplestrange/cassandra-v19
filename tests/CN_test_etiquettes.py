# ══════════════════════════════════════════════════════════════════════════════
# TITRE      : Bancs du registre des étiquettes
# LICENCE    : AGPL-3.0
# AUTEUR     : Atek Drisse
# GIT        : github.com/Marplestrange
# MAIL       : marplestrange@cassandra.center
# MODULE     : tests
# ZONE       : CN
# VERSION CN : 0.1.0  #f86379
# VERSION EC : néant
# EC LIÉES   : néant
# RÔLE       : Bancs du registre : usage réel fusionné, couleur, retour, cloisonnement par compte.
# MÉTHODE    : à compléter par l'auteur (comment le fichier s'y prend)
# ══════════════════════════════════════════════════════════════════════════════
# ▼▼▼ BORNE CN version=0.1.0 empreinte=f86379 ▼▼▼
"""Bancs du registre commun des étiquettes : déclarées et utilisées se rejoignent, chaque compte a le sien, un acte se défait."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
import CN_main as moteur                      # noqa: E402

BEA, ZOE = "bea@x.fr", "zoe@x.fr"


class Registre(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        mods = base / "modules"
        for m in ("etiquettes", "notes", "contacts", "droits", "comptes"):
            shutil.copytree(RACINE / "modules" / m, mods / m, ignore=shutil.ignore_patterns("__pycache__"))
        self.n = moteur.Noyau(base / "d", mods, {}, gerer_modules=True)
        self.n.brancher()
        self.addCleanup(self.n.arreter)
        for m in ("droits", "comptes", "notes", "contacts", "etiquettes"):
            self.assertTrue(self.n.activer(m)["ok"], m)

    def ex(self, cap, compte=BEA, **a):
        return self.n.executeur.executer(cap, "humain", a, compte=compte)

    def s(self, cap, compte=BEA, **a):
        r = self.ex(cap, compte=compte, **a)
        self.assertEqual(r["statut"], "faite", r)
        return r["resultat"]

    def noms(self, compte=BEA):
        return {e["nom"]: e for e in self.s("etiquettes.lister", compte=compte)["etiquettes"]}

    def test_une_etiquette_posee_a_la_main_apparait_avec_son_usage(self):
        self.s("notes.creer", titre="A", etiquettes=["urgent"])
        self.s("contacts.creer", display_name="Marc", emails=["m@x.fr"], tags="urgent, client")
        e = self.noms()
        self.assertEqual(e["urgent"]["usage"], {"notes": 1, "contacts": 1})
        self.assertFalse(e["urgent"]["declaree"])
        self.assertEqual(e["client"]["usage"], {"contacts": 1})

    def test_declarer_donne_une_couleur_et_se_defait(self):
        r = self.s("etiquettes.declarer", nom="urgent", couleur="#FF0000")
        self.assertEqual(self.noms()["urgent"]["couleur"], "#ff0000")
        self.assertTrue(self.noms()["urgent"]["declaree"])
        self.assertEqual(self.ex("etiquettes.declarer", nom="x", couleur="rouge")["statut"], "echec")
        self.assertEqual(self.ex("etiquettes.declarer", nom="a,b")["statut"], "echec")
        self.s("etiquettes.oublier", nom="urgent")
        self.assertNotIn("urgent", self.noms())

    def test_chaque_compte_a_son_registre(self):
        self.s("etiquettes.declarer", nom="perso", couleur="#00ff00")
        self.assertNotIn("perso", self.noms(ZOE))


if __name__ == "__main__":
    unittest.main()
# ▲▲▲ FIN BORNE CN ▲▲▲

# ═══ EXPLICATIF CN / EC ══════════════════════════════════════════════════
# CN : tout ce fichier est du nexus
# EC : néant (aucun point d'évolution déclaré pour l'instant)
# LIEN : à compléter (contrat, fichiers voisins)
