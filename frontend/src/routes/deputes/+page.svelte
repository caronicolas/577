<script lang="ts">
  import { apiBase } from '$lib/api';
  import { photoSecours } from '$lib/photo';
  import seatsData from '$lib/data/hemicycle-seats.json';

  interface Groupe {
    id: string;
    sigle: string;
    libelle: string;
    couleur: string | null;
    nb_deputes: number;
  }

  interface Depute {
    id: string;
    nom: string;
    num_departement: string | null;
    nom_circonscription: string | null;
    place_hemicycle: number | null;
    url_photo: string | null;
    groupe: Groupe | null;
  }

  interface Dept {
    code: string;
    nom: string;
  }

  let search = $state('');
  let selectedGroupe = $state('');
  let selectedDept = $state('');
  let sortBy = $state<'nom' | 'groupe' | 'departement'>('nom');
  let deputes = $state<Depute[]>([]);
  let total = $state(0);
  let loading = $state(true);

  let groupes = $state<Groupe[]>([]);
  let departements = $state<Dept[]>([]);

  // Fetch groups once
  fetch(`${apiBase}/groupes`)
    .then((r) => r.json())
    .then((data: Groupe[]) => {
      groupes = data.sort((a, b) => b.nb_deputes - a.nb_deputes);
    });

  // La numérotation des sièges va jusqu'à 650, avec des trous : comparer à 577 n'a pas de sens
  const sieges = new Set(seatsData.seats.map((s) => s.place));
  const hors_hemicycle = $derived(
    deputes.filter((d) => d.place_hemicycle == null || !sieges.has(d.place_hemicycle)).length
  );

  const hasFilters = $derived(!!search || !!selectedGroupe || !!selectedDept);

  const deputesTries = $derived.by(() => {
    const list = [...deputes];
    if (sortBy === 'groupe') {
      list.sort((a, b) => {
        const ga = a.groupe?.sigle ?? 'ZZZ';
        const gb = b.groupe?.sigle ?? 'ZZZ';
        return ga.localeCompare(gb) || a.nom.localeCompare(b.nom);
      });
    } else if (sortBy === 'departement') {
      list.sort((a, b) => {
        const da = a.num_departement ?? 'ZZZ';
        const db = b.num_departement ?? 'ZZZ';
        return da.localeCompare(db, undefined, { numeric: true }) || a.nom.localeCompare(b.nom);
      });
    }
    return list;
  });

  $effect(() => {
    const params = new URLSearchParams();
    if (search) params.set('q', search);
    if (selectedGroupe) params.set('groupe', selectedGroupe);
    if (selectedDept) params.set('departement', selectedDept);
    params.set('limit', '600');

    loading = true;
    fetch(`${apiBase}/deputes?${params}`)
      .then((r) => r.json())
      .then((data: { items: Depute[]; total: number }) => {
        deputes = data.items ?? [];
        total = data.total ?? 0;
        loading = false;

        // Build dept list from initial unfiltered load
        if (!selectedGroupe && !selectedDept && !search && departements.length === 0) {
          const seen = new Map<string, string>();
          for (const d of deputes) {
            if (d.num_departement && d.nom_circonscription && !seen.has(d.num_departement)) {
              seen.set(d.num_departement, d.nom_circonscription);
            }
          }
          departements = [...seen.entries()]
            .map(([code, nom]) => ({ code, nom }))
            .sort((a, b) => a.code.localeCompare(b.code, undefined, { numeric: true }));
        }
      });
  });

  function resetFilters() {
    search = '';
    selectedGroupe = '';
    selectedDept = '';
    sortBy = 'nom';
  }
</script>

<svelte:head>
  <title>Les 577 députés — les 577</title>
  <meta name="description" content="Liste des 577 députés de l'Assemblée Nationale, 17e législature. Filtrez par groupe parlementaire, département ou recherchez par nom." />
  <meta property="og:title" content="Les 577 députés — les 577" />
  <meta property="og:description" content="Liste des 577 députés de l'Assemblée Nationale, 17e législature. Filtrez par groupe parlementaire, département ou recherchez par nom." />
</svelte:head>

<div class="header">
  <h1>Députés</h1>
  <div class="filters">
    <input
      type="search"
      placeholder="Rechercher par nom…"
      bind:value={search}
      class="input"
    />
    <select bind:value={selectedGroupe} class="select">
      <option value="">Tous les groupes</option>
      {#each groupes as g (g.id)}
        <option value={g.sigle}>{g.sigle} — {g.libelle}</option>
      {/each}
    </select>
    <select bind:value={selectedDept} class="select select--sm">
      <option value="">Tous les dpts</option>
      {#each departements as d (d.code)}
        <option value={d.code}>{d.code} — {d.nom}</option>
      {/each}
    </select>
    <select bind:value={sortBy} class="select select--sm">
      <option value="nom">Tri : nom</option>
      <option value="groupe">Tri : groupe</option>
      <option value="departement">Tri : département</option>
    </select>
  </div>
</div>

{#if hasFilters}
  <div class="active-filters">
    {#if search}
      <span class="tag">"{search}" <button class="tag-remove" onclick={() => (search = '')} aria-label="Retirer la recherche">×</button></span>
    {/if}
    {#if selectedGroupe}
      <span class="tag">{selectedGroupe} <button class="tag-remove" onclick={() => (selectedGroupe = '')} aria-label="Retirer le filtre groupe">×</button></span>
    {/if}
    {#if selectedDept}
      {@const dept = departements.find((d) => d.code === selectedDept)}
      <span class="tag">{selectedDept}{dept ? ` — ${dept.nom}` : ''} <button class="tag-remove" onclick={() => (selectedDept = '')} aria-label="Retirer le filtre département">×</button></span>
    {/if}
    <button class="reset-btn" onclick={resetFilters}>Tout effacer</button>
  </div>
{/if}

{#if loading}
  <p class="muted">Chargement…</p>
{:else}
  <p class="count">
    {total} député{total > 1 ? 's' : ''}
    <span class="info-wrap" aria-describedby="info-tooltip">
      <span class="info-icon" aria-label="Information sur le nombre de députés">ⓘ</span>
      <span class="info-tooltip" id="info-tooltip" role="tooltip">
        L'Assemblée compte 577 sièges. Certains peuvent être vacants, en attendant un remplaçant
        ou une élection partielle.
        {#if hors_hemicycle > 0}
          {hors_hemicycle} député{hors_hemicycle > 1 ? 's n’ont' : ' n’a'} pas encore de place attribuée
          dans l'hémicycle, mais {hors_hemicycle > 1 ? 'figurent' : 'figure'} bien dans cette liste.
        {/if}
      </span>
    </span>
  </p>
  <ul class="grid">
    {#each deputesTries as d (d.id)}
      <li>
        <a href="/deputes/{d.id}" class="card">
          {#if d.url_photo}
            <img src={d.url_photo} alt={d.nom} class="photo" loading="lazy" use:photoSecours={{ id: d.id, nom: d.nom }} />
          {:else}
            <div class="photo placeholder"></div>
          {/if}
          <div class="info">
            <strong>{d.nom}</strong>
            {#if d.groupe?.sigle}
              <span
                class="badge"
                style="background: {d.groupe.couleur ?? 'var(--color-border)'}"
              >{d.groupe.sigle}</span>
            {/if}
            <span class="circ">{d.nom_circonscription ?? ''}</span>
          </div>
        </a>
      </li>
    {/each}
  </ul>
{/if}

<style>
  .header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 1rem;
    margin-bottom: 0.75rem;
  }

  h1 { font-size: 1.75rem; font-weight: 700; }

  .filters {
    display: flex;
    gap: 0.5rem;
    flex-wrap: wrap;
    align-items: center;
  }

  .input,
  .select {
    padding: 0.4rem 0.75rem;
    border: 1px solid var(--color-border);
    border-radius: var(--radius-sm);
    font-size: 0.9rem;
    background: var(--color-surface);
    color: var(--color-text);
    height: 2.1rem;
  }

  .input { min-width: 200px; }

  .select {
    min-width: 180px;
    cursor: pointer;
    appearance: none;
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 12 12'%3E%3Cpath fill='%236b6b66' d='M6 8L1 3h10z'/%3E%3C/svg%3E");
    background-repeat: no-repeat;
    background-position: right 0.6rem center;
    padding-right: 2rem;
  }

  .select--sm { min-width: 140px; }

  .active-filters {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.4rem;
    margin-bottom: 1rem;
  }

  .tag {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    padding: 0.2rem 0.5rem 0.2rem 0.65rem;
    background: var(--color-border);
    border-radius: 999px;
    font-size: 0.8rem;
    color: var(--color-text);
  }

  .tag-remove {
    display: flex;
    align-items: center;
    justify-content: center;
    background: none;
    border: none;
    padding: 0;
    width: 1rem;
    height: 1rem;
    font-size: 0.85rem;
    line-height: 1;
    color: var(--color-text-muted);
    cursor: pointer;
    border-radius: 50%;
  }

  .tag-remove:hover {
    background: rgba(0, 0, 0, 0.12);
    color: var(--color-text);
  }

  .reset-btn {
    padding: 0.2rem 0.6rem;
    font-size: 0.78rem;
    background: none;
    border: none;
    border-radius: var(--radius-sm);
    color: var(--color-text-muted);
    cursor: pointer;
    text-decoration: underline;
    white-space: nowrap;
  }

  .reset-btn:hover {
    color: var(--color-text);
  }

  .count {
    font-size: 0.85rem;
    color: var(--color-text-muted);
    margin-bottom: 1rem;
  }

  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
    gap: 1rem;
    list-style: none;
  }

  .card {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    padding: 0.75rem;
    background: var(--color-surface);
    border: 1px solid var(--color-border);
    border-radius: var(--radius-md);
    color: var(--color-text);
    transition: box-shadow 0.15s;
  }

  .card:hover {
    box-shadow: var(--shadow-md);
    text-decoration: none;
  }

  .photo {
    width: 44px;
    height: 44px;
    border-radius: 50%;
    object-fit: cover;
    flex-shrink: 0;
  }

  .placeholder {
    background: var(--color-border);
  }

  .info {
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
    overflow: hidden;
  }

  .info strong {
    font-size: 0.875rem;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .badge {
    display: inline-block;
    font-size: 0.7rem;
    font-weight: 700;
    padding: 0.1rem 0.4rem;
    border-radius: var(--radius-sm);
    color: #fff;
    width: fit-content;
  }

  .circ {
    font-size: 0.75rem;
    color: var(--color-text-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .muted { color: var(--color-text-muted); }

  .info-wrap {
    position: relative;
    display: inline-block;
    vertical-align: middle;
  }

  .info-icon {
    cursor: default;
    color: var(--color-text-muted);
    font-size: 0.85rem;
    user-select: none;
  }

  .info-tooltip {
    display: none;
    position: absolute;
    top: 0;
    left: calc(100% + 8px);
    width: 280px;
    background: var(--color-surface);
    border: 1px solid var(--color-border);
    border-radius: var(--radius-md);
    box-shadow: var(--shadow-md);
    padding: 0.6rem 0.75rem;
    font-size: 0.78rem;
    line-height: 1.5;
    color: var(--color-text);
    white-space: normal;
    z-index: 100;
    pointer-events: none;
  }

  .info-wrap:hover .info-tooltip,
  .info-wrap:focus-within .info-tooltip {
    display: block;
  }
</style>
