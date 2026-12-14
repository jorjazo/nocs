<script lang="ts">
  // Profiles (docs/ux.md §7, "Profiles"): the saved equipment profiles, and the one
  // chosen in full, edited in place: its devices and their connection, its optical
  // trains and its settings. Save keeps the edits; a connected profile takes them the
  // next time it connects. One button connects: Connect or Disconnect on the active
  // profile, "Use this profile" on another (ADR 0011).
  import Banner from "../../components/Banner.svelte";
  import Button from "../../components/Button.svelte";
  import Chip from "../../components/Chip.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import EmptyState from "../../components/EmptyState.svelte";
  import Icon from "../../components/Icon.svelte";
  import ScreenHeader from "../../components/ScreenHeader.svelte";
  import { connectProfile, deleteProfile, disconnectEquipment, getProfile, listDrivers, putProfile } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { choiceFor, driverChoices } from "../../lib/drivers";
  import { SOLVE_EXPOSURE } from "../../lib/equipment";
  import { errorText } from "../../lib/errors";
  import { formatDecimal } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import {
    draftOf,
    draftProblem,
    newProfileId,
    profileOf,
    type DraftProblem,
    type ProfileDraft,
  } from "../../lib/profiledraft";
  import { href, router } from "../../lib/router.svelte";
  import DevicesCard from "./DevicesCard.svelte";
  import ProfileSettings from "./ProfileSettings.svelte";
  import TrainCard from "./TrainCard.svelte";
  import type { Driver, Profile, ProfileSummary } from "../../lib/types";

  // Undefined: the active profile; null: a new one; else that profile.
  let { id }: { id?: string | null } = $props();

  const t = $derived(i18n.t);
  const locale = $derived(i18n.locale);
  const equipment = $derived(live.app.equipment ?? null);
  const connection = $derived(equipment?.connection ?? "disconnected");
  const profiles = $derived(
    Object.entries(equipment?.profiles ?? {}).sort(([, a], [, b]) => a.name.localeCompare(b.name)),
  );
  const isNew = $derived(id === null);
  const selected = $derived.by((): string | null => {
    if (id === null) return null;
    if (id !== undefined) return id;
    const active = equipment?.active;
    return active && equipment.profiles[active] ? active : (profiles[0]?.[0] ?? null);
  });
  const isActive = $derived(selected !== null && equipment?.active === selected);
  const connectedHere = $derived(isActive && connection !== "disconnected");

  // -- The catalog of drivers -----------------------------------------------------

  let drivers = $state<Driver[]>([]);
  $effect(() => {
    if (!auth.owner) return;
    listDrivers()
      .then((list) => (drivers = list))
      .catch(() => {});
  });
  const choices = $derived(driverChoices(drivers));

  // -- The profile and its draft ----------------------------------------------------

  let original = $state<Profile | null>(null);
  let draft = $state<ProfileDraft>(draftOf(null));
  // The profile as it would be saved from the draft it was loaded into: edits that
  // save the same profile (a chip pressed and pressed again) are not changes.
  let savedJson = $state(JSON.stringify(profileOf(draftOf(null), null, SOLVE_EXPOSURE)));
  // Which profile the draft holds (null: a new one); undefined while none is loaded.
  let loadedId = $state<string | null | undefined>(undefined);
  let loadError = $state("");

  // Reads nothing reactive: the effect that loads a profile calls it.
  function start(profile: Profile | null, id: string | null): void {
    const fresh = draftOf(profile);
    original = profile;
    draft = fresh;
    savedJson = JSON.stringify(profileOf(fresh, profile, SOLVE_EXPOSURE));
    loadedId = id;
  }

  $effect(() => {
    const wanted = selected;
    const owner = auth.owner;
    loadError = "";
    if (wanted === null || !owner) {
      start(null, null);
      return;
    }
    let current = true;
    loadedId = undefined;
    getProfile(wanted)
      .then((profile) => {
        if (current) start(profile, wanted);
      })
      .catch((e: unknown) => {
        if (current) loadError = errorText(e, t);
      });
    return () => {
      current = false;
    };
  });

  // The page shows and acts on a profile only once its own draft is in.
  const ready = $derived(loadedId === selected);
  const dirty = $derived(ready && JSON.stringify(profileOf(draft, original, SOLVE_EXPOSURE)) !== savedJson);
  let trainsValid = $state({ imaging: true, guiding: true });
  let settingsValid = $state(true);
  const problem = $derived(draftProblem(draft));
  const valid = $derived(!problem && trainsValid.imaging && trainsValid.guiding && settingsValid);

  function problemText(found: DraftProblem): string {
    switch (found.kind) {
      case "name":
        return t.editor.needName;
      case "driver":
        return t.editor.needDriver(t.roles[found.role]);
      case "sweep":
        return t.profiles.needSweepStep;
      case "optics":
        return t.profiles.needFocal(found.train === "imaging" ? t.profiles.imaging : t.profiles.guiding);
    }
  }

  // A line under the name: the telescope with its reducer, and the main camera.
  const description = $derived.by(() => {
    const parts: string[] = [];
    const optics = draft.imaging;
    if (optics.telescope.trim()) {
      const reducer = optics.reducer && optics.reducer !== 1 ? ` (${formatDecimal(optics.reducer, locale, 2)}×)` : "";
      parts.push(optics.telescope.trim() + reducer);
    }
    const camera = draft.devices.main_camera;
    if (camera) parts.push(choiceFor(choices, camera.driver, camera.model)?.model || camera.device || camera.driver);
    return parts.join(" · ");
  });

  // -- Actions -----------------------------------------------------------------------

  let busy = $state<"save" | "delete" | "connect" | "disconnect" | null>(null);
  let error = $state("");

  async function run(kind: NonNullable<typeof busy>, action: () => Promise<void>): Promise<void> {
    busy = kind;
    error = "";
    try {
      await action();
    } catch (e) {
      error = errorText(e, t);
    } finally {
      busy = null;
    }
  }

  function save(): Promise<void> {
    return run("save", async () => {
      const saving = profileOf(draft, original, SOLVE_EXPOSURE);
      const target = selected ?? newProfileId(draft.name, Object.keys(equipment?.profiles ?? {}));
      await putProfile(target, saving);
      if (selected === null) {
        router.go({ screen: "profiles", id: target });
        return;
      }
      const reloaded = await getProfile(target);
      // Another profile chosen meanwhile keeps its own draft.
      if (selected === target) start(reloaded, target);
    });
  }

  function remove(): Promise<void> {
    const target = selected;
    if (target === null) return Promise.resolve();
    return run("delete", async () => {
      await deleteProfile(target);
      router.go({ screen: "profiles" });
    });
  }

  // Another profile while one is connected: that one disconnects first.
  function use(): Promise<void> {
    const target = selected;
    if (target === null) return Promise.resolve();
    return run("connect", async () => {
      if (connection !== "disconnected" && !isActive) await disconnectEquipment();
      await connectProfile(target);
    });
  }

  const anyFailed = $derived(
    connectedHere && Object.values(equipment?.devices ?? {}).some((device) => device.status === "error"),
  );

  function summaryLine(summary: ProfileSummary): string {
    const parts: string[] = [];
    if (summary.focal_length) {
      const ratio = summary.focal_ratio ? ` f/${formatDecimal(summary.focal_ratio, locale, 1)}` : "";
      parts.push(`${formatDecimal(summary.focal_length, locale, 0)} mm${ratio}`);
    }
    if (summary.camera) parts.push(summary.camera);
    return parts.join(" · ");
  }

  const cameraSensor = $derived(connectedHere ? (live.app.cameras?.main_camera?.sensor ?? null) : null);
  const guideSensor = $derived(connectedHere ? (live.app.cameras?.guide_camera?.sensor ?? null) : null);
</script>

<ScreenHeader title={t.profiles.title} description={t.profiles.description}>
  {#snippet trailing()}
    {#if auth.owner && profiles.length > 0}
      <Button onclick={() => router.go({ screen: "profiles", id: null })}>
        <Icon name="plus" size={18} />{t.rig.newProfile}
      </Button>
    {/if}
  {/snippet}
</ScreenHeader>

{#snippet profileList()}
  <ul class="list">
    {#each profiles as [profileId, summary] (profileId)}
      <li>
        <a
          class="profile"
          href={href({ screen: "profiles", id: profileId })}
          aria-current={profileId === selected ? "page" : undefined}>
          <span class="profile-head">
            <span class="profile-name">{summary.name}</span>
            {#if profileId === equipment?.active}<Chip tone="accent">{t.profiles.active}</Chip>{/if}
          </span>
          {#if summaryLine(summary)}<span class="mono caption muted">{summaryLine(summary)}</span>{/if}
        </a>
      </li>
    {/each}
    {#if isNew}
      <li><span class="profile" aria-current="page"><span class="profile-name">{t.editor.newTitle}</span></span></li>
    {/if}
  </ul>
{/snippet}

{#if !live.synced}
  <p class="loading muted" role="status">{t.boot.loading}</p>
{:else if profiles.length === 0 && !isNew}
  <EmptyState icon="profiles" title={t.rig.noProfiles} body={t.rig.noProfilesBody}>
    {#snippet action()}
      {#if auth.owner}
        <Button variant="primary" onclick={() => router.go({ screen: "profiles", id: null })}>{t.rig.newProfile}</Button>
      {/if}
    {/snippet}
  </EmptyState>
{:else}
  <div class="layout">
    <aside class="saved" aria-labelledby="saved-title">
      <div class="saved-head">
        <h2 class="label" id="saved-title">{t.profiles.saved}</h2>
        <span class="mono caption muted">{profiles.length}</span>
      </div>
      {@render profileList()}
    </aside>

    <section class="detail card" aria-labelledby="profile-title">
      <!-- Phones: the profile is chosen from a list in the card. -->
      <label class="picker">
        <span class="label muted">{t.profiles.selected}</span>
        <select
          class="select-field"
          value={selected ?? ""}
          onchange={(event) => router.go({ screen: "profiles", id: event.currentTarget.value || null })}>
          {#each profiles as [profileId, summary] (profileId)}
            <option value={profileId}>{summary.name}{profileId === equipment?.active ? ` · ${t.profiles.active}` : ""}</option>
          {/each}
          {#if isNew}<option value="">{t.editor.newTitle}</option>{/if}
        </select>
      </label>

      <header class="detail-head">
        <div class="titles">
          <div class="name-line">
            <h2 class="title" id="profile-title">
              {isNew ? t.editor.newTitle : ready ? draft.name || t.editor.newTitle : (equipment?.profiles[selected ?? ""]?.name ?? "")}
            </h2>
            {#if isActive}<Chip tone={connectedHere ? "ok" : "accent"}>{connectedHere ? t.connection[connection] : t.profiles.active}</Chip>{/if}
          </div>
          {#if description && ready}<p class="muted">{description}</p>{/if}
        </div>
        {#if auth.owner && ready}
          <div class="actions">
            {#if dirty}<span class="caption muted">{t.profiles.unsaved}</span>{/if}
            <Button
              variant={dirty ? "primary" : "secondary"}
              busy={busy === "save"}
              disabled={!valid || (!dirty && !isNew)}
              onclick={() => void save()}>
              <Icon name="save" size={18} />{t.editor.save}
            </Button>
            {#if !isNew}
              <ConfirmButton
                icon="trash"
                label={t.editor.delete}
                confirmLabel={t.profiles.confirmDelete}
                busy={busy === "delete"}
                onconfirm={() => void remove()} />
              {#if connectedHere}
                {#if anyFailed}
                  <Button busy={busy === "connect"} onclick={() => void use()}>{t.rig.retry}</Button>
                {/if}
                <Button
                  variant="primary"
                  busy={busy === "disconnect"}
                  disabled={connection === "disconnecting"}
                  onclick={() => void run("disconnect", disconnectEquipment)}>
                  <Icon name="connect" size={18} />{t.rig.disconnect}
                </Button>
              {:else if isActive || connection === "disconnected"}
                <Button variant="primary" busy={busy === "connect"} disabled={dirty} onclick={() => void use()}>
                  <Icon name="connect" size={18} />{isActive ? t.profiles.connect : t.profiles.use}
                </Button>
              {:else}
                <Button busy={busy === "connect"} disabled={dirty} onclick={() => void use()}>{t.profiles.use}</Button>
              {/if}
            {/if}
          </div>
        {/if}
      </header>

      {#if dirty && connectedHere}
        <Banner icon="info">{t.profiles.appliesNext}</Banner>
      {:else if dirty && !isNew}
        <p class="caption muted">{t.profiles.saveBeforeConnect}</p>
      {/if}
      {#if loadError}<Banner icon="alert" tone="error">{loadError}</Banner>{/if}
      {#if error}<Banner icon="alert" tone="error">{error}</Banner>{/if}

      {#if !ready}
        {#if !loadError}<p class="muted" role="status">{t.boot.loading}</p>{/if}
      {:else}
        <DevicesCard bind:draft {choices} connected={connectedHere} {connection} />

        <section class="trains" aria-labelledby="trains-title">
          <h2 class="heading" id="trains-title">{t.profiles.trains}</h2>
          <div class="train-grid">
            <TrainCard bind:draft train="imaging" sensor={cameraSensor} bind:valid={trainsValid.imaging} disabled={!auth.owner} />
            <TrainCard bind:draft train="guiding" sensor={guideSensor} bind:valid={trainsValid.guiding} disabled={!auth.owner} />
          </div>
        </section>

        <ProfileSettings bind:draft connected={connectedHere} bind:valid={settingsValid} disabled={!auth.owner} />

        {#if auth.owner && problem}<p class="caption muted problem">{problemText(problem)}</p>{/if}
      {/if}
    </section>
  </div>
{/if}

<style>
  .loading {
    padding: var(--space-8) 0;
  }
  .layout {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--space-6);
    align-items: start;
    padding-bottom: var(--space-8);
  }
  .saved {
    display: none;
    flex-direction: column;
    gap: var(--space-2);
  }
  .saved-head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
  }
  .list {
    display: grid;
    gap: var(--space-2);
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .profile {
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    height: 100%;
    padding: var(--space-3) var(--space-4);
    border: 1px solid var(--line);
    border-radius: var(--radius-md);
    background: var(--surface);
    color: var(--text);
    text-decoration: none;
  }
  .profile:hover {
    border-color: var(--faint);
  }
  .profile[aria-current="page"] {
    border: 2px solid var(--accent);
    padding: calc(var(--space-3) - 1px) calc(var(--space-4) - 1px);
  }
  .profile-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }
  .profile-name {
    font-weight: 600;
    overflow-wrap: anywhere;
  }
  .detail {
    display: flex;
    flex-direction: column;
    gap: var(--space-6);
    min-width: 0;
    padding-top: var(--space-6);
    padding-bottom: var(--space-6);
  }
  .picker {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .detail-head {
    display: flex;
    flex-wrap: wrap;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-3) var(--space-4);
    padding-bottom: var(--space-4);
    border-bottom: 1px solid var(--line);
  }
  .titles {
    flex: 1 1 16rem;
    min-width: 0;
  }
  .name-line {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-2);
  }
  .trains {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    padding-top: var(--space-6);
    border-top: 1px solid var(--line);
  }
  .train-grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--space-4);
    align-items: start;
  }
  .detail > :global(.settings) {
    padding-top: var(--space-6);
    border-top: 1px solid var(--line);
  }
  .problem {
    text-align: right;
  }
  /* A tablet: the saved profiles in a row over the profile. */
  @media (min-width: 768px) {
    .saved {
      display: flex;
    }
    .list {
      grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
    }
    .picker {
      display: none;
    }
    .train-grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
  }
  /* A PC: the saved profiles in a column at the left. */
  @media (min-width: 1100px) {
    .layout {
      grid-template-columns: 280px minmax(0, 1fr);
    }
    .list {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
