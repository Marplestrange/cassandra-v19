# ══════════════════════════════════════════════════════════════════════════════
# TITRE      : Evolution : Le séparateur d'Orfan ne part JAMAIS chez le modèle. Sans cache (par défaut) : le même texte qu'avant, séparateur retiré. Avec cache : la partie stable (la fonction, le profil, le contrat, (référence)
# LICENCE    : AGPL-3.0
# AUTEUR     : Atek Drisse
# GIT        : github.com/Marplestrange
# MAIL       : marplestrange@cassandra.center
# MODULE     : evolution
# ZONE       : EC
# RUNTIME    : python
# VERSION CN : néant
# VERSION EC : EC0 (référence 0.3.0)  #46eae6
# HÔTE CN    : CN_module.py · contenu_du_prompt @1.0
# RÔLE       : Le séparateur d'Orfan ne part JAMAIS chez le modèle. Sans cache (par défaut) : le même texte qu'avant, séparateur retiré. Avec cache : la partie stable (la fonction, le profil, le contrat,.
# MÉTHODE    : fonction pure extraite automatiquement du nexus : la fermeture est copiée mot pour mot ; le corpus vient des appels littéraux du dépôt et d'une synthèse par type.
# ══════════════════════════════════════════════════════════════════════════════
# ▼▼▼ BORNE EC point=contenu_du_prompt contrat=@1.0 version=EC0 empreinte=46eae6 ▼▼▼

SEPARATEUR_CACHE = "<!--orfan:variable-->"

def contenu_du_prompt(prompt, avec_cache: bool = False):
    """Le séparateur d'Orfan ne part JAMAIS chez le modèle. Sans cache (par défaut) : le même texte qu'avant, séparateur retiré. Avec cache : la partie stable (la fonction, le profil, le contrat,
    les règles) devient un bloc marqué `cache_control`, la partie qui change (tombes, stratégie) un second bloc. Un endpoint qui refuse le marqueur est rejoué en texte simple par le module Modèles."""
    stable, sep, variable = str(prompt).partition(SEPARATEUR_CACHE)
    if not sep:
        return str(prompt)
    retour = chr(10)
    stable, variable = stable.rstrip(retour), variable.lstrip(retour)
    if not avec_cache:
        return stable + retour + variable
    return [{"type": "text", "text": stable + retour, "cache_control": {"type": "ephemeral"}}, {"type": "text", "text": retour + variable}]

def point_contenu_du_prompt(entree):
    """Le point d'évolution `contenu_du_prompt` (contrat 1.0)."""
    return {"valeur": contenu_du_prompt(entree["prompt"], entree["avec_cache"])}

# ▲▲▲ FIN BORNE EC ▲▲▲

# ═══ EXPLICATIF CN / EC ═══════════════════════════════════════════════════════
# EC : `point_contenu_du_prompt(entree)` est le point d'évolution. Les fonctions du fichier d'origine dont il dépend sont COPIÉES ici : une EC ne peut importer que la bibliothèque standard pure.
#      L'évolution peut en remplacer le corps ; elle ne peut changer ni la signature ni la forme de la sortie.
# CN : appelée par la façade de evolution (CN_module.py) par ctx.point, qui ne transmet que les champs utiles.
# LIEN : contrat dans contrats/CN_contenu_du_prompt.json ; corpus doré dans contrats/CN_contenu_du_prompt.corpus.json (sorties de l'ancien code, données synthétiques).
