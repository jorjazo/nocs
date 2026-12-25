<script lang="ts">
  // The header over every view (docs/ux.md §1): the logo, a menu of the views, the
  // active profile and how the box stands. A running sequence or plan, something on
  // Profiles or System that needs a look, and updates show as dots on the menu's
  // button and on their view; views that exclude the one at work are dimmed and lead
  // to it.
  import { auth } from "../lib/auth.svelte";
  import { i18n } from "../lib/i18n";
  import { live } from "../lib/live.svelte";
  import { href, router, VIEWS, type View } from "../lib/router.svelte";
  import { boxAttention, profilesAttention, storageAttention, systemAttention } from "../lib/sections";
  import { isWorkView, workingView } from "../lib/sequence";
  import { viewOf } from "../lib/views";
  import Icon from "./Icon.svelte";

  const t = $derived(i18n.t);
  const current = $derived(viewOf(router.route));

  // A sequence or the plan that runs (or waits paused, or on you) is one tap away.
  const run = $derived(live.app.sequence?.run ?? null);
  const session = $derived(run && run.state !== "finished" ? run.state : null);
  const working = $derived(workingView(run, live.app.jobs));
  const runView = $derived<View | null>(session ? (working === "plan" ? "plan" : "sequence") : null);
  function blocked(view: View): boolean {
    return isWorkView(view) && working !== null && working !== view;
  }

  type Dot = "run" | "paused" | "problem" | "warning" | "updates";
  const dots = $derived.by((): Partial<Record<View, Dot>> => {
    const found: Partial<Record<View, Dot>> = {};
    if (runView && session) found[runView] = session === "paused" || session === "pausing" ? "paused" : "run";
    if (live.synced) {
      const profiles = profilesAttention(live.app);
      if (profiles) found.profiles = profiles;
      const box = boxAttention(live.app, auth.owner);
      if (box) found.system = box;
    }
    return found;
  });
  // The button carries the most urgent dot of the views it hides.
  const buttonDot = $derived.by((): Dot | null => {
    const all = Object.values(dots);
    for (const dot of ["problem", "warning", "run", "paused", "updates"] as const) {
      if (all.includes(dot)) return dot;
    }
    return null;
  });
  function dotText(dot: Dot): string {
    if (dot === "run" || dot === "paused") return session ? t.session.states[session] : "";
    if (dot === "updates") return t.header.updates;
    return t.header.attention[dot];
  }

  // The active profile, when there is one.
  const equipment = $derived(live.app.equipment ?? null);
  const profileName = $derived(equipment?.active ? (equipment.profiles[equipment.active]?.name ?? null) : null);

  // The box: its name and a word for its health (and storage, where frames go).
  const system = $derived(live.app.system ?? null);
  const health = $derived.by((): "ok" | "warning" | "problem" => {
    const all = [systemAttention(system), storageAttention(live.app.storage, live.app.share)];
    if (all.includes("problem")) return "problem";
    return all.includes("warning") ? "warning" : "ok";
  });

  let open = $state(false);
  let root = $state<HTMLElement | null>(null);
  let button = $state<HTMLButtonElement | null>(null);

  // Closed again whenever the screen changes.
  $effect(() => {
    void router.route;
    open = false;
  });
  $effect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      if (root && !root.contains(event.target as Node)) open = false;
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        open = false;
        button?.focus();
      }
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape);
    };
  });
</script>

<header class="header">
  <div class="inner">
    <a class="brand" href={href({ screen: "tonight" })} aria-label="NOCS">
      <span class="logo"><Icon name="logo" size={22} /></span>
      <span class="name">NOCS</span>
    </a>
    <span class="divider" aria-hidden="true"></span>
    <nav class="views" bind:this={root} aria-label={t.tabs.label}>
      <button
        type="button"
        class="current"
        bind:this={button}
        aria-expanded={open}
        aria-controls="view-menu"
        onclick={() => (open = !open)}>
        <Icon name={current} size={18} />
        <span class="current-name">{t.tabs[current]}</span>
        {#if buttonDot}
          <span class="dot {buttonDot}" aria-hidden="true"></span>
          <span class="visually-hidden">{dotText(buttonDot)}</span>
        {/if}
        <span class="chevron" class:open><Icon name="chevronDown" size={18} /></span>
      </button>
      <ul class="menu" id="view-menu" hidden={!open}>
        {#each VIEWS as view (view)}
          {@const dot = dots[view]}
          <li>
            <a
              href={href({ screen: blocked(view) && working ? working : view })}
              aria-current={view === current ? "page" : undefined}
              class:blocked={blocked(view)}
              onclick={() => (open = false)}>
              <Icon name={view} size={20} />
              <span class="item">
                <span>{t.tabs[view]}</span>
                {#if blocked(view) && working}<span class="caption muted">{t.tabs.busy(t.tabs[working])}</span>{/if}
              </span>
              {#if dot}
                <span class="dot {dot}" aria-hidden="true"></span>
                <span class="visually-hidden">{dotText(dot)}</span>
              {/if}
            </a>
          </li>
        {/each}
      </ul>
    </nav>
    <div class="status">
      {#if profileName}
        <a class="pill profile" href={href({ screen: "profiles" })}>
          <span class="muted">{t.header.profile}</span>
          <span class="strong">{profileName}</span>
        </a>
      {/if}
      {#if system}
        <a class="pill box {health}" href={href({ screen: "system", section: "status" })}>
          <span class="led" aria-hidden="true"></span>
          <span class="box-name">{system.hostname}</span>
          <span class="box-health">· {t.header.health[health]}</span>
        </a>
      {/if}
    </div>
  </div>
</header>

<style>
  .header {
    position: sticky;
    top: 0;
    z-index: 20;
    background: var(--surface);
    border-bottom: 1px solid var(--line);
    padding-top: env(safe-area-inset-top);
  }
  .inner {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    max-width: var(--page-width-columns);
    min-height: var(--header-height);
    margin: 0 auto;
    padding: 0 var(--margin);
  }
  .brand {
    display: inline-flex;
    align-items: center;
    gap: var(--space-2);
    color: var(--text);
    text-decoration: none;
  }
  .logo {
    display: grid;
    place-items: center;
    width: 32px;
    height: 32px;
    border-radius: var(--radius);
    background: var(--accent);
    color: var(--on-accent);
  }
  .name {
    display: none;
    font-family: var(--font-display);
    font-size: 16px;
    font-weight: 700;
  }
  .divider {
    display: none;
    width: 1px;
    height: 24px;
    background: var(--line);
  }
  .views {
    position: relative;
  }
  .current {
    display: inline-flex;
    align-items: center;
    gap: var(--space-2);
    min-height: 36px;
    padding: 0 var(--space-2) 0 var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--raised);
    color: var(--text);
    font-weight: 600;
    cursor: pointer;
  }
  .current :global(.icon) {
    color: var(--accent);
  }
  .current .chevron :global(.icon) {
    color: var(--muted);
    transition: transform 100ms ease-out;
  }
  .chevron.open :global(.icon) {
    transform: rotate(180deg);
  }
  .menu {
    position: absolute;
    top: calc(100% + 6px);
    left: 0;
    z-index: 30;
    min-width: 240px;
    margin: 0;
    padding: var(--space-1);
    list-style: none;
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--surface);
    box-shadow: var(--shadow);
  }
  .menu[hidden] {
    display: none;
  }
  .menu a {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    min-height: 40px;
    padding: var(--space-1) var(--space-3);
    border-radius: var(--radius);
    color: var(--text);
    text-decoration: none;
  }
  .menu a:hover {
    background: var(--raised);
  }
  .menu a :global(.icon) {
    color: var(--muted);
  }
  .menu a[aria-current="page"] {
    background: var(--accent-container);
    color: var(--on-accent-container);
    font-weight: 600;
  }
  .menu a[aria-current="page"] :global(.icon) {
    color: inherit;
  }
  .menu a.blocked {
    opacity: 0.5;
  }
  .item {
    display: flex;
    flex: 1;
    flex-direction: column;
    min-width: 0;
  }
  /* A circle running or worth a look, a square paused or a warning, a diamond a
     problem: the shape tells them apart too. */
  .dot {
    flex: none;
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--accent);
  }
  .dot.run {
    background: var(--ok);
  }
  .dot.updates {
    background: var(--info);
  }
  .dot.paused,
  .dot.warning {
    border-radius: 1px;
    background: var(--warning);
  }
  .dot.problem {
    border-radius: 1px;
    transform: rotate(45deg);
    background: var(--error);
  }
  .status {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    margin-left: auto;
    min-width: 0;
  }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: var(--space-1);
    min-height: 28px;
    padding: 0 var(--space-3);
    border-radius: 999px;
    font-size: 12px;
    font-weight: 500;
    text-decoration: none;
    white-space: nowrap;
  }
  .profile {
    display: none;
    border: 1px solid var(--line);
    background: var(--raised);
    color: var(--text);
    border-radius: var(--radius);
    font-size: 13px;
  }
  .strong {
    font-weight: 600;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .box {
    background: var(--ok-container);
    color: var(--on-ok-container);
  }
  .box.warning {
    background: var(--warning-container);
    color: var(--on-warning-container);
  }
  .box.problem {
    background: var(--error-container);
    color: var(--on-error-container);
  }
  .led {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: currentColor;
  }
  .box-health {
    display: none;
  }
  @media (min-width: 768px) {
    .inner {
      padding: 0 var(--space-6);
    }
    .name,
    .divider {
      display: inline-flex;
    }
    .box-health {
      display: inline;
    }
  }
  @media (min-width: 1000px) {
    .profile {
      display: inline-flex;
      max-width: 320px;
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .current .chevron :global(.icon) {
      transition: none;
    }
  }
</style>
