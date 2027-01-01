/**
 * Photos de députés avec secours.
 *
 * Les photos sont servies par assemblee-nationale.fr. Quand elles sont indisponibles
 * (maintenance, photo pas encore publiée), on essaie Datan, puis on affiche les initiales.
 *
 * Usage : <img src={d.url_photo} alt={d.nom} use:photoSecours={{ id: d.id, nom: d.nom }} />
 */
export interface PhotoParams {
  id: string;
  nom: string;
}

function urlDatan(id: string): string {
  return `https://datan.fr/assets/imgs/deputes_original/depute_${id.replace('PA', '')}.png`;
}

/** Première lettre du prénom et du nom : « Jean-Luc Le Gall » → « JG ». */
export function initiales(nom: string): string {
  const mots = nom.trim().split(/\s+/).filter(Boolean);
  if (mots.length === 0) return '';
  const lettres = mots.length === 1 ? [mots[0]] : [mots[0], mots[mots.length - 1]];
  return lettres.map((m) => m[0].toLocaleUpperCase('fr-FR')).join('');
}

function imageInitiales(nom: string): string {
  // initiales() ne garde que deux caractères, mais ils viennent de données externes
  const texte = initiales(nom).replace(/[<>&"']/g, '');
  const svg =
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">' +
    '<rect width="100" height="100" fill="#e4e4e0"/>' +
    '<text x="50" y="52" text-anchor="middle" dominant-baseline="middle" ' +
    'font-family="system-ui, sans-serif" font-size="38" font-weight="600" fill="#6b6b66">' +
    `${texte}</text></svg>`;
  return `data:image/svg+xml,${encodeURIComponent(svg)}`;
}

export function photoSecours(img: HTMLImageElement, params: PhotoParams) {
  let { id, nom } = params;
  let etape = 0;

  function surErreur() {
    etape += 1;
    if (etape === 1) img.src = urlDatan(id);
    else if (etape === 2) img.src = imageInitiales(nom);
  }

  img.addEventListener('error', surErreur);

  return {
    update(suivant: PhotoParams) {
      // Même <img> réutilisée pour un autre député (infobulle de l'hémicycle)
      if (suivant.id !== id) etape = 0;
      ({ id, nom } = suivant);
    },
    destroy() {
      img.removeEventListener('error', surErreur);
    },
  };
}
