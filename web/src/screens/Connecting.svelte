<script lang="ts">
  // Before anything else, the app asks the box where it stands: "Connecting…" while
  // it does (shown only if that takes a moment), and what to check when the box
  // cannot be reached.
  import Button from "../components/Button.svelte";
  import Chip from "../components/Chip.svelte";
  import Icon from "../components/Icon.svelte";
  import SetupFrame from "../components/SetupFrame.svelte";
  import ThemeButton from "../components/ThemeButton.svelte";
  import { auth } from "../lib/auth.svelte";
  import { errorText } from "../lib/errors";
  import { i18n } from "../lib/i18n";

  let { unreachable }: { unreachable: boolean } = $props();

  const t = $derived(i18n.t);
  let busy = $state(false);

  async function retry(): Promise<void> {
    busy = true;
    try {
      await auth.refresh();
    } finally {
      busy = false;
    }
  }
</script>

<div class:delayed={!unreachable}>
  <SetupFrame>
    {#snippet aside()}
      <Chip tone={unreachable ? "error" : "neutral"}>{unreachable ? t.boot.offline : t.boot.connecting}</Chip>
      <ThemeButton />
    {/snippet}

    {#if unreachable}
      <article class="setup-card">
        <div class="head">
          <span class="badge"><Icon name="offline" /></span>
          <header>
            <h1 class="title">{t.boot.unreachable}</h1>
            <p class="lead">{auth.error?.network ? t.boot.unreachableBody : errorText(auth.error, t)}</p>
          </header>
        </div>
        <section class="check">
          <h2 class="label muted">{t.boot.check}</h2>
          <ul>
            <li><Icon name="wifi" size={20} /><span>{t.boot.checkNetwork}</span></li>
            <li><Icon name="server" size={20} /><span>{t.boot.checkPower}</span></li>
          </ul>
        </section>
        <footer class="actions">
          <Button variant="primary" {busy} onclick={() => void retry()}><Icon name="restart" size={18} />{t.boot.retry}</Button>
        </footer>
      </article>
    {:else}
      <article class="setup-card loading" role="status">
        <span class="spinner" aria-hidden="true"></span>
        <header>
          <h1 class="title">{t.boot.loading}</h1>
          <p class="lead">{t.boot.loadingBody}</p>
        </header>
        <span class="mono muted where">{location.host}</span>
      </article>
    {/if}
  </SetupFrame>
</div>

<style>
  .head {
    display: flex;
    align-items: flex-start;
    gap: var(--space-4);
  }
  .head header {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .badge {
    display: grid;
    flex-shrink: 0;
    place-items: center;
    width: 44px;
    height: 44px;
    border-radius: var(--radius-md);
    background: var(--error-container);
    color: var(--on-error-container);
  }
  .check {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    padding: var(--space-4);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--raised);
  }
  .check h2 {
    margin: 0;
  }
  ul {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  li {
    display: flex;
    align-items: flex-start;
    gap: var(--space-3);
    color: var(--text);
  }
  li :global(svg) {
    flex-shrink: 0;
    color: var(--muted);
  }
  .actions {
    display: flex;
    justify-content: flex-end;
    padding-top: var(--space-4);
    border-top: 1px solid var(--line);
  }
  /* A quick answer never shows it: it fades in only if the box takes a moment. */
  .delayed {
    animation: appear 0.3s ease-out 0.4s both;
  }
  .loading {
    align-items: center;
    text-align: center;
  }
  .loading header {
    align-items: center;
  }
  .spinner {
    width: 32px;
    height: 32px;
    border: 3px solid var(--line);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.9s linear infinite;
  }
  .where {
    font-size: 13px;
  }
  @keyframes spin {
    to {
      transform: rotate(360deg);
    }
  }
  @keyframes appear {
    from {
      opacity: 0;
    }
  }
</style>
