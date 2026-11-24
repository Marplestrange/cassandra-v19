# ══════════════════════════════════════════════════════════════════════════════
# TITRE      : Le registre commun des étiquettes
# LICENCE    : AGPL-3.0
# AUTEUR     : Atek Drisse
# GIT        : github.com/Marplestrange
# MAIL       : marplestrange@cassandra.center
# MODULE     : etiquettes
# ZONE       : CN
# VERSION CN : 0.1.0  #be9e8c
# VERSION EC : néant
# EC LIÉES   : néant
# RÔLE       : Le registre commun des étiquettes d'un compte : nom et couleur, partagés par Notes, Répertoire et Courrier.
# MÉTHODE    : à compléter par l'auteur (comment le fichier s'y prend)
# ══════════════════════════════════════════════════════════════════════════════
# ▼▼▼ BORNE CN version=0.1.0 empreinte=be9e8c ▼▼▼
"""Le registre commun des étiquettes : un nom et une couleur par étiquette, partagés par Notes, Répertoire et Courrier.

Une étiquette posée à la main sur une note ou une fiche existait sans registre : ce module les rassemble (déclarées + réellement utilisées, avec leur compte
d'usage par module) sans rien réécrire chez les autres."""
import re
import time

SYSTEME = ("noyau", "systeme", "")
COULEUR = re.compile(r"^#[0-9a-fA-F]{6}$")


def propre_nom(nom):
    n = " ".join(str(nom or "").split())[:40]
    if not n or "," in n or ";" in n:
        raise ValueError("une étiquette a un nom court, sans virgule ni point-virgule")
    return n


def brancher(ctx):
    db = ctx.stockage

    def compte_agit():
        c = ctx.compte
        if not c or c in SYSTEME:
            raise ValueError("un registre d'étiquettes est celui d'un compte : aucun compte n'agit")
        return c

    def usages():
        """{nom: {"notes": n, "contacts": n}} d'après ce que les autres modules disent déjà ; un module en panne ne vide pas le registre."""
        out = {}
        try:
            for nom, n in (ctx.executer_lecture("notes.lister", limite=1) or {}).get("etiquettes", []):
                out.setdefault(nom, {})["notes"] = n
        except Exception:
            pass
        try:
            for f in (ctx.executer_lecture("contacts.lister", limite=1000) or {}).get("contacts", []):
                for t in str(f.get("tags") or "").replace(";", ",").split(","):
                    t = t.strip()
                    if t:
                        out.setdefault(t, {})["contacts"] = out.get(t, {}).get("contacts", 0) + 1
        except Exception:
            pass
        return out

    def lister(c):
        compte = compte_agit()
        decl = {r["nom"]: r["couleur"] for r in db.lire("SELECT nom, couleur FROM etiquettes WHERE compte=?", (compte,))}
        u = usages()
        return {"etiquettes": [{"nom": n, "couleur": decl.get(n, ""), "declaree": n in decl, "usage": u.get(n, {}), "total": sum(u.get(n, {}).values())}
                               for n in sorted(set(decl) | set(u), key=str.lower)]}

    def declarer(c, nom="", couleur=""):
        compte = compte_agit()
        n = propre_nom(nom)
        col = str(couleur or "").strip()
        if col and not COULEUR.match(col):
            raise ValueError("une couleur s'écrit #rrggbb")
        avant = db.lire("SELECT couleur FROM etiquettes WHERE compte=? AND nom=?", (compte, n))
        db.ecrire("INSERT INTO etiquettes(compte, nom, couleur, cree) VALUES (?,?,?,?) ON CONFLICT(compte, nom) DO UPDATE SET couleur=excluded.couleur", (compte, n, col.lower(), time.time()))
        return {"compte": compte, "nom": n, "couleur": col.lower(), "avant": avant[0]["couleur"] if avant else None}

    def prouver_declaree(c, res):
        r = db.lire("SELECT couleur FROM etiquettes WHERE compte=? AND nom=?", (res["compte"], res["nom"]))
        return bool(r) and r[0]["couleur"] == res["couleur"]

    def defaire_declaree(c, res):
        if res["avant"] is None:
            db.ecrire("DELETE FROM etiquettes WHERE compte=? AND nom=?", (res["compte"], res["nom"]))
        else:
            db.ecrire("UPDATE etiquettes SET couleur=? WHERE compte=? AND nom=?", (res["avant"], res["compte"], res["nom"]))

    def oublier(c, nom=""):
        compte = compte_agit()
        n = propre_nom(nom)
        r = db.lire("SELECT couleur, cree FROM etiquettes WHERE compte=? AND nom=?", (compte, n))
        if not r:
            raise ValueError("cette étiquette n'est pas déclarée")
        db.ecrire("DELETE FROM etiquettes WHERE compte=? AND nom=?", (compte, n))
        return {"compte": compte, "nom": n, "couleur": r[0]["couleur"], "cree": r[0]["cree"]}

    def prouver_oubliee(c, res):
        return not db.lire("SELECT 1 FROM etiquettes WHERE compte=? AND nom=?", (res["compte"], res["nom"]))

    def defaire_oubliee(c, res):
        db.ecrire("INSERT OR REPLACE INTO etiquettes(compte, nom, couleur, cree) VALUES (?,?,?,?)", (res["compte"], res["nom"], res["couleur"], res["cree"]))

    ctx.implementer("lister", lister)
    ctx.implementer("declarer", declarer, prouver_declaree, defaire_declaree, simuler=lambda x, nom="", **_: "déclarerait l'étiquette « %s »" % nom)
    ctx.implementer("oublier", oublier, prouver_oubliee, defaire_oubliee,
                    simuler=lambda x, nom="", **_: "retirerait « %s » du registre (les notes et fiches qui la portent la gardent)" % nom)
# ▲▲▲ FIN BORNE CN ▲▲▲

# ═══ EXPLICATIF CN / EC ══════════════════════════════════════════════════
# CN : tout ce fichier est du nexus
# EC : néant (aucun point d'évolution déclaré pour l'instant)
# LIEN : à compléter (contrat, fichiers voisins)
