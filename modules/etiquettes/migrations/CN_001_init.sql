-- Le registre des étiquettes d'un compte : un nom, une couleur. Notes, Répertoire et Courrier s'y retrouvent ; une étiquette utilisée sans être déclarée apparaît quand même (sans couleur).
CREATE TABLE etiquettes(compte TEXT NOT NULL, nom TEXT NOT NULL, couleur TEXT NOT NULL DEFAULT '', cree REAL NOT NULL, PRIMARY KEY(compte, nom));
