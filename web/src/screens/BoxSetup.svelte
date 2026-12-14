<script lang="ts">
  // The appliance's first run, right after the owner pairs: in steps, the access
  // point's country and own password, maybe a home network, the box's name, maybe its
  // site, and a last look at what will happen. Nothing is sent
  // before that last step: the access point restarts (and this phone drops off it)
  // only once its instructions are on screen. Full screen, before anything else.
  import Banner from "../components/Banner.svelte";
  import Chip from "../components/Chip.svelte";
  import Button from "../components/Button.svelte";
  import CountrySelect from "../components/CountrySelect.svelte";
  import Icon from "../components/Icon.svelte";
  import TextField from "../components/TextField.svelte";
  import SitePosition from "../components/SitePosition.svelte";
  import SegmentedControl from "../components/SegmentedControl.svelte";
  import SetupFrame from "../components/SetupFrame.svelte";
  import ThemeButton from "../components/ThemeButton.svelte";
  import Toggle from "../components/Toggle.svelte";
  import WifiPicker from "../components/WifiPicker.svelte";
  import { auth } from "../lib/auth.svelte";
  import {
    hostName,
    setupSteps,
    siteProblem,
    wifiPassword as checkWifiPassword,
    type SetupStep,
    type SiteChoice,
  } from "../lib/boxsetup";
  import { activateSite, addSite, putSite, setUpNetwork } from "../lib/api";
  import { isCountry } from "../lib/countries";
  import { errorText } from "../lib/errors";
  import { i18n } from "../lib/i18n";
  import { live } from "../lib/live.svelte";
  import { onAir } from "../lib/network";
  import { radioKeydown } from "../lib/radiogroup";
  import { positionText } from "../lib/sites";
  import { boxSetup, guessCountry } from "../lib/setup.svelte";

  const t = $derived(i18n.t);
  const network = $derived(live.app.network ?? null);
  const ap = $derived(network?.ap_ssid ?? "NOCS");
  const current = $derived(live.app.system?.hostname ?? "nocs");
  const rename = $derived(auth.owner && (live.app.system?.operations.includes("hostname.set") ?? false));
  const steps = $derived(setupSteps({ rename }));

  let index = $state(0);
  const step = $derived<SetupStep>(steps[Math.min(index, steps.length - 1)] ?? "review");

  let country = $state(guessCountry());
  let password = $state("");
  let joining = $state(false);
  let ssid = $state("");
  let wifiPassword = $state("");
  let openNetwork = $state(false);
  // Starts as the box's name now; the owner may keep it.
  let name = $state<string | null>(null);
  const nameShown = $derived(name ?? current);
  const host = $derived((rename ? hostName(nameShown) : null) ?? current);
  const join = $derived(joining && ssid.trim() ? ssid.trim() : null);
  // The box on its access point (this phone, most likely, on it too); otherwise on a
  // network or a cable, where the access point takes the new password next time.
  const onAp = $derived(network ? onAir(network).ap : false);

  // The site: the active one if the box has one already (it may have been set up
  // before), or a new one typed in, or filled from a mount or GPS that happens to be
  // connected; or none for now.
  const sites = $derived(live.app.sites ?? null);
  const savedSites = $derived(
    Object.entries(sites?.saved ?? {}).sort(([, a], [, b]) => (a.name || "").localeCompare(b.name || "")),
  );
  let siteNow = $state(true);
  let sitePick = $state<string | null>(null);
  const siteSelected = $derived(sitePick ?? sites?.active ?? "new");
  let siteName = $state("");
  let latitude = $state<number | null>(null);
  let longitude = $state<number | null>(null);
  let elevation = $state<number | null>(null);
  let positionValid = $state(true);
  // A new site saved by an apply that then failed: a retry edits it instead.
  let created = $state<string | null>(null);
  const siteChoice = $derived<SiteChoice>(
    !siteNow
      ? null
      : siteSelected !== "new" && sites?.saved[siteSelected]
        ? { saved: siteSelected }
        : { new: { name: siteName, latitude, longitude, elevation } },
  );
  // A site an earlier apply saved, which the choice no longer names: it stays saved.
  const createdLeft = $derived.by(() => {
    if (created === null) return null;
    if (siteChoice !== null && !("saved" in siteChoice && siteChoice.saved !== created)) return null;
    return sites?.saved[created]?.name || t.sites.unnamed;
  });
  // The new site's or the saved one's name and position, for the review.
  const siteSummary = $derived.by(() => {
    if (siteChoice === null) return null;
    const site = "saved" in siteChoice ? sites?.saved[siteChoice.saved] : siteChoice.new;
    if (!site || site.latitude === null || site.longitude === null) return null;
    return {
      name: (site.name ?? "").trim() || t.sites.unnamed,
      // A new site without an elevation is saved at 0 m.
      where: where(site.latitude, site.longitude, site.elevation ?? 0),
    };
  });
  const where = (latitude: number, longitude: number, elevation: number | null) =>
    positionText({ latitude, longitude, elevation }, t.boxView, i18n.locale);
  // What the step shows follows what it would save.
  const siteMode = $derived(siteChoice !== null && "saved" in siteChoice ? "saved" : "new");
  let siteGroup = $state<HTMLDivElement>();

  let busy = $state(false);
  let error = $state("");
  let fieldError = $state("");

  const countryName = $derived.by(() => {
    const name = new Intl.DisplayNames([i18n.locale], { type: "region" }).of(country) ?? country;
    return name === country ? country : `${country} — ${name}`;
  });

  function passwordProblem(value: string): string {
    const problem = checkWifiPassword(value);
    if (problem === "short") return t.boxSetup.passwordShort;
    if (problem === "long") return t.boxSetup.passwordLong;
    if (problem === "ascii") return t.boxSetup.passwordAscii;
    return "";
  }

  // The current step's own check before the next one: its message, or "".
  function check(): string {
    if (step === "accessPoint") return passwordProblem(password);
    if (step === "wifi" && joining) {
      if (!ssid.trim()) return t.boxSetup.ssidMissing;
      if (!openNetwork) return passwordProblem(wifiPassword);
    }
    if (step === "name" && hostName(nameShown) === null) return t.network.nameInvalid;
    if (step === "site") {
      const problem = siteProblem(siteChoice);
      if (problem === "name") return t.sites.needName;
      if (problem === "position") return t.sites.needPosition;
      if (siteChoice !== null && "new" in siteChoice && !positionValid) return t.boxSetup.siteInvalid;
    }
    return "";
  }

  let heading = $state<HTMLHeadingElement>();

  function go(to: number): void {
    error = "";
    fieldError = "";
    index = Math.max(0, Math.min(to, steps.length - 1));
    // The new step's title takes the focus, so a screen reader starts there.
    queueMicrotask(() => heading?.focus());
  }

  // The site first: it is quick, and the network may drop this phone right after.
  async function saveSite(): Promise<void> {
    if (siteChoice === null) return;
    if ("saved" in siteChoice) {
      if (siteChoice.saved !== sites?.active) await activateSite(siteChoice.saved);
      return;
    }
    const { name: siteNamed, latitude: lat, longitude: lon, elevation: elev } = siteChoice.new;
    if (lat === null || lon === null) return;
    const site = { name: siteNamed.trim(), latitude: lat, longitude: lon, elevation: elev ?? 0 };
    if (created === null) created = await addSite(site);
    else await putSite(created, site);
    if (created !== sites?.active) await activateSite(created);
  }

  async function next(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    error = "";
    fieldError = check();
    if (fieldError || (step === "accessPoint" && !isCountry(country))) return;
    if (step !== "review") {
      go(index + 1);
      return;
    }
    if (!isCountry(country)) return;
    const wanted = rename ? hostName(nameShown) : null;
    const renamed = wanted !== null && wanted !== current;
    busy = true;
    try {
      await saveSite();
    } catch (e) {
      // The network waits for the site; without it, the owner can go on.
      error = `${errorText(e, t)} ${t.boxSetup.siteFailed}`;
      busy = false;
      return;
    }
    try {
      await setUpNetwork({
        country,
        password,
        join: join ? { ssid: join, password: openNetwork ? null : wifiPassword || null } : null,
        hostname: renamed ? wanted : null,
      });
      boxSetup.done = { ssid: join, accessPoint: ap, host, renamed, onAp };
      password = wifiPassword = "";
    } catch (e) {
      error = errorText(e, t);
    } finally {
      busy = false;
    }
  }
</script>

<SetupFrame>
  {#snippet aside()}
    {#if boxSetup.done}
      <Chip tone="ok">{t.boxSetup.doneEyebrow}</Chip>
    {:else}
      <span class="label muted aside">{t.boxSetup.title}</span>
    {/if}
    <ThemeButton />
  {/snippet}

  {#if boxSetup.done}
    {@const done = boxSetup.done}
    <article class="setup-card">
      <div class="done-head">
        <span class="badge"><Icon name="check" /></span>
        <header>
          <h1 class="display">{t.boxSetup.doneTitle}</h1>
          <p class="lead">
            {done.ssid ? t.boxSetup.doneJoinBody : done.onAp ? t.boxSetup.doneApBody : t.boxSetup.doneKeepBody}
          </p>
        </header>
      </div>
      <ol class="todo">
        {#if done.ssid || done.onAp}
          <li>
            <span class="label muted">{done.ssid ? t.boxSetup.doneConnect : t.boxSetup.doneReconnect}</span>
            <span class="mono value">{done.ssid ?? done.accessPoint}</span>
          </li>
        {/if}
        <li>
          <span class="label muted">{t.boxSetup.doneOpen}</span>
          <span class="mono value">http://{done.host}.local</span>
        </li>
      </ol>
      {#if done.ssid}
        <p class="caption muted">{t.boxSetup.doneFallback(done.ssid, done.accessPoint)}</p>
      {:else if !done.onAp}
        <p class="caption muted">{t.boxSetup.doneKeepNote(done.accessPoint)}</p>
      {/if}
      {#if done.renamed}<p class="caption muted">{t.boxSetup.pairAgain}</p>{/if}
      <footer class="actions end">
        <Button variant="primary" onclick={() => (boxSetup.done = null)}>{t.boxSetup.continue}</Button>
      </footer>
    </article>
  {:else}
    <div class="progress">
      <div class="progress-line">
        <span class="label step">{t.boxSetup.stepOf(index + 1, steps.length)} · {t.boxSetup.steps[step]}</span>
        {#if step === "accessPoint"}
          <span class="mono muted">{ap}</span>
        {:else if step === "wifi" || step === "site"}
          <Chip>{t.boxSetup.optional}</Chip>
        {/if}
      </div>
      <ol class="steps" style:grid-template-columns="repeat({steps.length}, 1fr)">
        {#each steps as s, i (s)}
          <li class:reached={i <= index} aria-current={i === index ? "step" : undefined}>
            <span class="visually-hidden">{t.boxSetup.steps[s]}</span>
          </li>
        {/each}
      </ol>
    </div>

    <form class="setup-card" onsubmit={next} novalidate>
      <header>
        <h1 class="title" tabindex="-1" bind:this={heading}>{t.boxSetup.titles[step]}</h1>
        {#if step === "accessPoint"}
          <p class="lead">{t.boxSetup.body}</p>
        {:else if step === "wifi"}
          <p class="lead">{t.boxSetup.wifiBody}</p>
        {:else if step === "name"}
          <p class="lead">{t.boxSetup.nameBody}</p>
        {:else if step === "site"}
          <p class="lead">{t.boxSetup.siteBody}</p>
        {:else}
          <p class="lead">{t.boxSetup.reviewBody}</p>
        {/if}
      </header>

      {#if step === "accessPoint"}
        <div class="note info" role="note">
          <Icon name="usb" size={20} />
          <p>{t.boxSetup.usb}</p>
        </div>
        <CountrySelect label={t.boxSetup.country} hint={t.boxSetup.countryHint} bind:value={country} />
        <TextField
          label={t.boxSetup.password}
          hint={t.boxSetup.passwordHint}
          error={fieldError || undefined}
          placeholder={t.boxSetup.passwordPlaceholder}
          type="password"
          autocomplete="new-password"
          bind:value={password}
          required
          minlength={8}
          maxlength={63} />
      {:else if step === "wifi"}
        <Toggle
          label={t.boxSetup.joinToggle}
          hint={t.boxSetup.joinToggleHint}
          checked={joining}
          onchange={(on) => {
            joining = on;
            fieldError = "";
          }} />
        {#if joining}
          <WifiPicker label={t.wifi.found} bind:value={ssid} bind:open={openNetwork} />
          {#if !openNetwork}
            <TextField
              label={t.boxSetup.wifiPassword}
              placeholder={ssid.trim() ? t.boxSetup.wifiPasswordFor(ssid.trim()) : undefined}
              type="password"
              autocomplete="off"
              bind:value={wifiPassword}
              maxlength={63} />
          {/if}
          {#if fieldError}<Banner icon="alert" tone="error">{fieldError}</Banner>{/if}
        {:else}
          <p class="note">{t.boxSetup.wifiSkipped}</p>
        {/if}
      {:else if step === "name"}
        <TextField
          label={t.boxSetup.name}
          hint={t.boxSetup.nameHint}
          error={fieldError || undefined}
          autocomplete="off"
          bind:value={() => nameShown, (v) => (name = v)}
          required
          maxlength={63} />
        <div class="note address">
          <span class="label muted">{t.boxSetup.resultingAddress}</span>
          <span class="mono value">http://{hostName(nameShown) ?? "…"}.local</span>
        </div>
      {:else if step === "site"}
        <Toggle
          label={t.boxSetup.siteToggle}
          hint={t.boxSetup.siteToggleHint}
          checked={siteNow}
          onchange={(on) => {
            siteNow = on;
            fieldError = "";
          }} />
        {#if siteNow}
          {#if savedSites.length > 0}
            <SegmentedControl
              label={t.boxSetup.site}
              options={[
                { value: "saved", label: t.boxSetup.siteSaved },
                { value: "new", label: t.boxSetup.siteNew },
              ]}
              value={siteMode}
              onchange={(mode) => {
                fieldError = "";
                sitePick = mode === "new" ? "new" : (sites?.active ?? savedSites[0]?.[0] ?? "new");
              }} />
          {/if}
          {#if siteMode === "saved"}
            <div
              class="sites"
              role="radiogroup"
              tabindex="-1"
              aria-label={t.boxSetup.siteSaved}
              bind:this={siteGroup}
              onkeydown={(event) => radioKeydown(event, siteGroup)}>
              {#each savedSites as [id, site] (id)}
                <button
                  type="button"
                  class="site"
                  role="radio"
                  aria-checked={siteSelected === id}
                  tabindex={siteSelected === id ? 0 : -1}
                  onclick={() => (sitePick = id)}>
                  <span class="site-text">
                    <span class="heading">{site.name || t.sites.unnamed}</span>
                    <span class="mono muted">{where(site.latitude, site.longitude, site.elevation ?? null)}</span>
                  </span>
                  {#if id === sites?.active}<Chip tone="ok">{t.boxSetup.active}</Chip>{/if}
                </button>
              {/each}
            </div>
          {:else}
            <TextField
              label={t.sites.name}
              bind:value={siteName}
              maxlength={80}
              placeholder={t.sites.namePlaceholder} />
            <SitePosition bind:latitude bind:longitude bind:elevation bind:valid={positionValid} available />
          {/if}
          {#if fieldError}<Banner icon="alert" tone="error">{fieldError}</Banner>{/if}
        {:else}
          <p class="note">{t.boxSetup.siteSkipped}</p>
        {/if}
      {:else}
        <dl class="summary">
          <div>
            <dt class="label muted">{t.boxSetup.accessPoint}</dt>
            <dd><span class="mono">{ap}</span> · {t.boxSetup.accessPointValue(countryName)}</dd>
          </div>
          <div>
            <dt class="label muted">{t.boxSetup.homeWifi}</dt>
            <dd class:mono={join !== null}>{join ?? t.boxSetup.noWifi}</dd>
          </div>
          <div>
            <dt class="label muted">{t.boxSetup.address}</dt>
            <dd class="mono">http://{host}.local</dd>
          </div>
          <div>
            <dt class="label muted">{t.boxSetup.site}</dt>
            <dd>
              {#if siteSummary}
                {siteSummary.name} · <span class="mono">{siteSummary.where}</span>
              {:else}
                {t.boxSetup.noSite}
              {/if}
              {#if createdLeft !== null}<span class="caption muted kept">{t.boxSetup.siteKept(createdLeft)}</span>{/if}
            </dd>
          </div>
        </dl>
        <div class="note info after" role="note">
          <span class="after-title"><Icon name="info" size={20} /><span class="label">{t.boxSetup.after}</span></span>
          <ul>
            {#if join}
              <li>{t.boxSetup.afterJoin(join, host)}</li>
              <li>{t.boxSetup.afterFallback}</li>
            {:else if onAp}
              <li>{t.boxSetup.afterAp(ap, host)}</li>
            {:else}
              <li>{t.boxSetup.afterKeep(ap, host)}</li>
            {/if}
            {#if host !== current}<li>{t.boxSetup.pairAgain}</li>{/if}
          </ul>
        </div>
      {/if}

      {#if error}<Banner icon="alert" tone="error">{error}</Banner>{/if}

      <footer class="actions">
        <Button variant="secondary" disabled={busy || index === 0} onclick={() => go(index - 1)}>
          {t.boxSetup.back}
        </Button>
        <Button variant="primary" type="submit" {busy} disabled={step === "accessPoint" && !isCountry(country)}>
          {step === "review" ? t.boxSetup.submit : t.boxSetup.next}
        </Button>
      </footer>
    </form>
  {/if}
</SetupFrame>

<style>
  .aside {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .progress {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }
  .progress-line {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
    min-height: 24px;
  }
  .step {
    color: var(--accent);
    font-variant-numeric: tabular-nums;
  }
  .steps {
    display: grid;
    gap: var(--space-1);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .steps li {
    height: 6px;
    border-radius: 3px;
    background: var(--high);
  }
  .steps .reached {
    background: var(--accent);
  }
  .note {
    padding: var(--space-3) var(--space-4);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--raised);
    color: var(--muted);
  }
  .info {
    display: flex;
    align-items: flex-start;
    gap: var(--space-3);
    border-color: var(--info);
    background: color-mix(in srgb, var(--info-container) 30%, transparent);
    color: var(--text);
  }
  .info > :global(svg),
  .after-title :global(svg) {
    flex-shrink: 0;
    color: var(--info);
  }
  .address {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
  }
  .value {
    color: var(--text);
    font-size: 15px;
    overflow-wrap: anywhere;
  }
  .sites {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
  }
  .site {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
    padding: var(--space-3) var(--space-4);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--raised);
    text-align: left;
    cursor: pointer;
  }
  .site[aria-checked="true"] {
    border-color: var(--accent);
    background: color-mix(in srgb, var(--accent) var(--tint), var(--raised));
  }
  .site-text {
    display: flex;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
  }
  .site-text .mono {
    font-size: 12px;
  }
  .summary {
    display: flex;
    flex-direction: column;
    margin: 0;
  }
  .summary div {
    display: grid;
    grid-template-columns: 140px 1fr;
    gap: var(--space-3);
    padding: var(--space-3) 0;
    border-bottom: 1px solid var(--line);
  }
  .summary div:first-child {
    padding-top: 0;
  }
  .summary dd {
    margin: 0;
    overflow-wrap: anywhere;
  }
  .kept {
    display: block;
    margin-top: var(--space-1);
  }
  .after {
    flex-direction: column;
  }
  .after-title {
    display: flex;
    align-items: center;
    gap: var(--space-2);
  }
  .after ul {
    display: flex;
    flex-direction: column;
    gap: var(--space-2);
    margin: 0;
    padding-left: var(--space-6);
  }
  .done-head {
    display: flex;
    align-items: flex-start;
    gap: var(--space-4);
  }
  .done-head header {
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
    border-radius: 50%;
    background: var(--ok-container);
    color: var(--on-ok-container);
  }
  .todo {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    margin: 0;
    padding: 0;
    list-style: none;
    counter-reset: todo;
  }
  .todo li {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    padding: var(--space-3) var(--space-4);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    background: var(--raised);
    counter-increment: todo;
  }
  .todo li .label::before {
    content: counter(todo) ". ";
  }
  .actions {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-3);
    padding-top: var(--space-4);
    border-top: 1px solid var(--line);
  }
  .actions.end {
    justify-content: flex-end;
  }
  @media (max-width: 420px) {
    .summary div {
      grid-template-columns: 1fr;
      gap: var(--space-1);
    }
    .actions.end :global(.button) {
      flex: 1;
    }
  }
</style>
