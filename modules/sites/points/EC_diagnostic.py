# ══════════════════════════════════════════════════════════════════════════════
# TITRE      : Sites : Ce que la dernière mesure dit de la panne, en une phrase : où chercher d'abord (référence)
# LICENCE    : AGPL-3.0
# AUTEUR     : Atek Drisse
# GIT        : github.com/Marplestrange
# MAIL       : marplestrange@cassandra.center
# MODULE     : sites
# ZONE       : EC
# RUNTIME    : python
# VERSION CN : néant
# VERSION EC : EC0 (référence 0.3.0)  #4ee3b5
# HÔTE CN    : CN_module.py · diagnostic @1.0
# RÔLE       : Ce que la dernière mesure dit de la panne, en une phrase : où chercher d'abord.
# MÉTHODE    : fonction pure extraite automatiquement du nexus : la fermeture est copiée mot pour mot ; le corpus vient des appels littéraux du dépôt et d'une synthèse par type.
# ══════════════════════════════════════════════════════════════════════════════
# ▼▼▼ BORNE EC point=diagnostic contrat=@1.0 version=EC0 empreinte=4ee3b5 ▼▼▼

def diagnostic(code, erreur):
    """Ce que la dernière mesure dit de la panne, en une phrase : où chercher d'abord."""
    e = (erreur or "").lower()
    if code is not None:
        try:
            n = int(code)
        except (TypeError, ValueError):
            n = 0
        if n >= 500:
            return "Le serveur répond, mais par une erreur (HTTP %d) : ce qui sert le site derrière lui est en panne ou saturé." % n
        if n in (401, 403):
            return "Le serveur répond « accès refusé » (HTTP %d) : le site est protégé, ou ses droits de lecture ont changé." % n
        if n == 404:
            return "Le serveur répond, mais la page d'accueil est introuvable (HTTP 404) : site vidé, mal configuré, ou retiré du serveur."
        return "Le serveur répond par le code HTTP %d, qui n'est pas une page servie." % n
    if "adresse interne" in e:
        return "Le nom mène à une adresse interne : la sonde ne sort que vers l'Internet public."
    if "timed out" in e or "timeout" in e:
        return "Aucune réponse dans le délai : serveur surchargé, coupé du réseau, ou pare-feu."
    if any(x in e for x in ("name or service", "getaddrinfo", "nodename", "name resolution", "no address")):
        return "Le nom ne se résout plus : zone DNS, serveur de noms, ou nom de domaine échu."
    if any(x in e for x in ("certificate", "ssl", "tls")):
        return "La connexion chiffrée échoue : certificat échu, pour un autre nom, ou réglage TLS."
    if "refused" in e:
        return "Connexion refusée : le serveur web ne tourne pas, ou le port 443 est fermé."
    if "reset" in e:
        return "Connexion coupée par le serveur : il a accepté puis lâché la requête."
    return "Le site ne répond pas%s." % (" : " + str(erreur)[:120] if erreur else "")

def point_diagnostic(entree):
    """Le point d'évolution `diagnostic` (contrat 1.0)."""
    return {"valeur": diagnostic(entree["code"], entree["erreur"])}

# ▲▲▲ FIN BORNE EC ▲▲▲

# ═══ EXPLICATIF CN / EC ═══════════════════════════════════════════════════════
# EC : `point_diagnostic(entree)` est le point d'évolution. Les fonctions du fichier d'origine dont il dépend sont COPIÉES ici : une EC ne peut importer que la bibliothèque standard pure.
#      L'évolution peut en remplacer le corps ; elle ne peut changer ni la signature ni la forme de la sortie.
# CN : appelée par la façade de sites (CN_module.py) par ctx.point, qui ne transmet que les champs utiles.
# LIEN : contrat dans contrats/CN_diagnostic.json ; corpus doré dans contrats/CN_diagnostic.corpus.json (sorties de l'ancien code, données synthétiques).
