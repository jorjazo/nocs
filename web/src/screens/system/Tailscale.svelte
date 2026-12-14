<script lang="ts">
  // System → Network → Tailscale, where Tailscale runs on the box: the tailnet it is on, and on the
  // appliance (nocs-system's tailscale group) joining and leaving it, and HTTPS there.
  // The owner's devices on that tailnet pair without the passphrase. Observers do not
  // get it.
  import Banner from "../../components/Banner.svelte";
  import Button from "../../components/Button.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import CopyButton from "../../components/CopyButton.svelte";
  import { ApiError, setTailscaleHttps, tailscaleLogin, tailscaleLogout } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { errorText } from "../../lib/errors";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";

  const t = $derived(i18n.t);
  const tailscale = $derived(live.app.tailscale ?? null);
  const can = (op: string) => auth.owner && (live.app.system?.operations.includes(op) ?? false);

  const summary = $derived.by(() => {
    if (!tailscale) return "";
    if (tailscale.state === "running") return tailscale.name ?? t.tailscale.states.running;
    return t.tailscale.states[tailscale.state];
  });

  const https = $derived(tailscale?.https ?? null);
  const address = $derived(`${https?.on ? "https" : "http"}://${tailscale?.name ?? ""}`);
  // This page came over HTTPS by that name: it goes when HTTPS does.
  const viaHttps = $derived(location.protocol === "https:" && location.hostname === tailscale?.name);

  let busy = $state<"login" | "logout" | "https" | null>(null);
  let error = $state("");
  // The sign-in link, from asking to join: the state only says that a sign-in waits.
  let link = $state<string | null>(null);
  const pending = $derived(tailscale?.signing_in ?? false);
  $effect(() => {
    if (!pending) link = null;
  });

  async function login(): Promise<void> {
    link = (await tailscaleLogin()).auth_url;
  }

  async function setHttps(on: boolean): Promise<void> {
    const back = on || !viaHttps ? null : `http://${location.hostname}/${location.hash}`;
    try {
      await setTailscaleHttps(on);
    } catch (e) {
      // Switching it off may cut this very answer.
      if (!(back && e instanceof ApiError && e.network)) throw e;
    }
    // Once the box no longer leads its plain address here.
    if (back) setTimeout(() => location.replace(back), 1500);
  }

  async function act(which: "login" | "logout" | "https", run: () => Promise<void>): Promise<void> {
    busy = which;
    error = "";
    try {
      await run();
    } catch (e) {
      error = errorText(e, t);
    } finally {
      busy = null;
    }
  }
</script>

{#if tailscale && auth.owner}
  <div class="tailscale">
    <div class="head">
      <h3 class="label">{t.tailscale.title}</h3>
      <span class="caption muted">{summary}</span>
    </div>
    {#if tailscale.state !== "running"}<p class="where">{t.tailscale.states[tailscale.state]}</p>{/if}

    {#if tailscale.state === "running"}
      <dl class="facts">
        {#if tailscale.name}
          <dt>{t.tailscale.address}</dt>
          <dd><code>{address}</code><CopyButton text={address} /></dd>
        {/if}
        {#if tailscale.tailnet}
          <dt>{t.tailscale.tailnet}</dt>
          <dd>{tailscale.tailnet}</dd>
        {/if}
      </dl>
      {#if tailscale.user}
        <p class="caption muted">{t.tailscale.pairing(tailscale.user)}</p>
      {:else}
        <Banner icon="alert" tone="warning">{t.tailscale.tagged}</Banner>
      {/if}
      {#if https}
        <h4 class="label muted subsection">{t.tailscale.https.title}</h4>
        {#if https.on}
          <p>{t.tailscale.https.on}</p>
          {#if !https.available}
            <Banner icon="alert" tone="warning">{t.tailscale.https.unavailable}</Banner>
          {:else if !viaHttps}
            <a class="link" href="{address}/{location.hash}">{t.tailscale.https.open}</a>
          {/if}
        {:else if !https.available}
          <p class="muted">{t.tailscale.https.unavailable}</p>
          <a class="link" href="https://login.tailscale.com/admin/dns" target="_blank" rel="noopener noreferrer">
            {t.tailscale.https.console}
          </a>
        {:else}
          <p>{t.tailscale.https.off}</p>
          <Banner icon="alert" tone="warning">{t.tailscale.https.public(tailscale.name ?? "")}</Banner>
          {#if !can("tailscale.https")}
            <p class="muted">{t.tailscale.https.command}</p>
            <p class="command"><code>sudo tailscale serve --bg {https.target}</code><CopyButton text="sudo tailscale serve --bg {https.target}" /></p>
          {/if}
        {/if}
        {#if can("tailscale.https") && (https.on || https.available)}
          <div class="buttons">
            <ConfirmButton
              label={https.on ? t.tailscale.https.turnOff : t.tailscale.https.turnOn}
              confirmLabel={https.on ? t.tailscale.https.confirmOff : t.tailscale.https.confirmOn}
              busy={busy === "https"}
              disabled={busy !== null}
              onconfirm={() => act("https", () => setHttps(!https.on))} />
          </div>
          {#if busy === "https" && !https.on}<p class="caption muted" role="status">{t.tailscale.https.wait}</p>{/if}
        {/if}
      {/if}
    {:else if tailscale.state === "needs_approval"}
      <p class="muted">{t.tailscale.approval}</p>
    {:else if pending && link}
      <p>{t.tailscale.signIn}</p>
      <a class="link" href={link} target="_blank" rel="noopener noreferrer">{link}</a>
    {:else if pending}
      <p class="muted">{t.tailscale.pending}</p>
    {:else if tailscale.state !== "starting"}
      <p class="muted">{can("tailscale.login") ? t.tailscale.joinHint : t.tailscale.notHere}</p>
    {/if}

    <div class="buttons">
      {#if tailscale.state !== "running" && tailscale.state !== "starting" && can("tailscale.login")}
        <Button variant={pending && link ? "secondary" : "primary"} busy={busy === "login"} onclick={() => act("login", login)}>
          {pending ? (link ? t.tailscale.newLink : t.tailscale.showLink) : t.tailscale.join}
        </Button>
      {/if}
      {#if tailscale.state !== "needs_login" && can("tailscale.logout")}
        <ConfirmButton
          label={t.tailscale.leave}
          confirmLabel={t.tailscale.confirmLeave}
          busy={busy === "logout"}
          disabled={busy !== null}
          onconfirm={() => act("logout", tailscaleLogout)} />
      {/if}
    </div>
    {#if error}<p class="error">{error}</p>{/if}
  </div>
{/if}

<style>
  .tailscale {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin-top: var(--space-2);
    padding: var(--space-3);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--raised);
  }
  .head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: var(--space-2);
  }
  .head h3 {
    margin: 0;
  }
  .facts {
    display: grid;
    gap: var(--space-1);
    margin: 0;
  }
  .facts dt {
    color: var(--muted);
  }
  .subsection {
    margin: var(--space-3) 0 0;
  }
  .command {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0 var(--space-3);
  }
  .command code {
    overflow-wrap: anywhere;
    user-select: all;
  }
  .facts dd {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0 var(--space-3);
    margin: 0 0 var(--space-2);
    overflow-wrap: anywhere;
  }
  .facts code {
    font-size: 17px;
    user-select: all;
  }
  .link {
    color: var(--accent);
    overflow-wrap: anywhere;
  }
  .buttons {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-3);
  }
  .error {
    color: var(--error);
    overflow-wrap: anywhere;
  }
</style>
