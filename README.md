# Données cyclistes

Paquet de résultats, classements, coureurs et équipes, construit à partir de [Wikidata](https://www.wikidata.org/) (CC0), par son service officiel. Mis à jour pendant les courses et les 3 jours suivants, plus une collecte complète par semaine.

- `build_pack.py` : collecte et contrôle des données.
- `state.json` : date de la dernière collecte complète.
- `docs/update.json` : dernière version publiée, avec son empreinte SHA-256.
- `docs/data-N.json.gz` : le paquet de données.

Rien n'est publié si plus de 10 % des requêtes échouent.
