<script lang="ts">
  // A night's list (#/plan/nights/<id>), in front of people: a tap on a target and the
  // telescope goes there, leaving the one before. On top, where it is: the stack as it
  // grows, or, for an eyepiece, the pad and "it is in the eyepiece", which teaches NOCS
  // where to centre. Edit changes the list; nothing moves the telescope then.
  import { onDestroy } from "svelte";
  import Banner from "../../components/Banner.svelte";
  import Button from "../../components/Button.svelte";
  import Chip, { type Tone } from "../../components/Chip.svelte";
  import ConfirmButton from "../../components/ConfirmButton.svelte";
  import EmptyState from "../../components/EmptyState.svelte";
  import Icon from "../../components/Icon.svelte";
  import NumberField from "../../components/NumberField.svelte";
  import Toggle from "../../components/Toggle.svelte";
  import { deleteTour, forgetEyepiece, getVisibility, goTour, markEyepiece, saveTour, stopTour } from "../../lib/api";
  import { auth } from "../../lib/auth.svelte";
  import { holder } from "../../lib/camera.svelte";
  import { plannedName } from "../../lib/catalog.svelte";
  import { errorText } from "../../lib/errors";
  import { formatDecimal, formatDuration, formatNight, formatTime } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { DEFAULT_EXPOSURE, evening, exportList, importTargets, sameList, setsSoon, siteZone, skyKey, upNow, type Up } from "../../lib/night";
  import { moved, newId } from "../../lib/plan";
  import { planSide } from "../../lib/planside.svelte";
  import { href, router } from "../../lib/router.svelte";
  import { isActive, isTourRun } from "../../lib/sequence";
  import type { NightList, SkyVisibility, TourTarget } from "../../lib/types";
  import MountPad from "../devices/MountPad.svelte";
  import AddTargets from "./AddTargets.svelte";

  let { id }: { id: string } = $props();

  const t = $derived(i18n.t);
  const n = $derived(t.byHand);
  const locale = $derived(i18n.locale);
  const owner = $derived(auth.owner);
  const stored = $derived(live.app.tour?.lists.find((l) => l.id === id) ?? null);
  // What is being changed, until the server's list says the same.
  let draft = $state.raw<NightList | null>(null);
  const list = $derived(draft?.id === id ? draft : stored);
  const stacks = $derived((list?.mode ?? "stack") === "stack");
  const targets = $derived(list?.targets ?? []);
  const following = $derived(live.app.tour?.current?.list === id ? live.app.tour.current : null);
  const target = $derived(targets.find((one) => one.id === following?.target) ?? null);

  $effect(() => planSide.set("hand"));

  let now = $state(Date.now());
  $effect(() => {
    const timer = setInterval(() => (now = Date.now()), 30_000);
    return () => clearInterval(timer);
  });

  function name(one: TourTarget): string {
    if (one.body) return t.live.bodies[one.body];
    return plannedName({ name: one.name, object: one.object ?? null }, locale);
  }

  // -- How each stands in the sky -------------------------------------------------------

  let sky = $state<{ keys: string; night: SkyVisibility } | null>(null);
  const keys = $derived(targets.map(skyKey).join(";"));
  const night = $derived(list?.night);
  // Another night's times say nothing of what is up now.
  const tonight = $derived(night === evening(new Date(now), siteZone(live.app.sites)));
  $effect(() => {
    const asked = keys;
    const date = night;
    if (!asked || !date) return;
    getVisibility(asked.split(";"), 0, date)
      .then((found) => {
        if (asked === keys) sky = { keys: asked, night: found };
      })
      .catch(() => {}); // no site: the list works without it
  });
  function up(index: number): Up | null {
    return sky && sky.keys === keys ? upNow(sky.night, index, now) : null;
  }
  function upText(how: Up): string {
    if (how.state === "down") return n.down;
    if (how.state === "later") return n.rises(formatTime(how.from, locale));
    const high = n.altitude(formatDecimal(how.altitude, locale, 0));
    return how.until === null ? `${high} · ${n.allNight}` : `${high} · ${n.until(formatTime(how.until, locale))}`;
  }
  const soon = $derived(target ? setsSoon(up(targets.indexOf(target)), now) : null);

  // -- Where the telescope is -----------------------------------------------------------

  const run = $derived(live.app.sequence?.run ?? null);
  const running = $derived(isTourRun(run) && isActive(run));
  const mountJob = $derived(holder(live.app.jobs, "mount"));
  const going = $derived(
    mountJob !== null && (mountJob.info.kind === "center" || mountJob.info.kind === "find" || mountJob.info.kind === "goto"),
  );
  const marking = $derived(mountJob?.info.kind === "eyepiece");
  const stack = $derived(live.app.stack?.current ?? null);
  const picture = $derived(stack?.preview ?? null);
  // How the way to this target ended, for an eyepiece: null once nothing is known of it (it
  // was stopped, or nocsd started again).
  const arrival = $derived.by((): { there: boolean; why: string } | null => {
    const last = target?.body === "moon" ? live.app.finder : live.app.centering;
    if (!following?.job || last?.job !== following.job) return null;
    if (last.state === "succeeded") return { there: true, why: "" };
    if (last.state !== "failed") return null;
    return { there: false, why: ("failure" in last ? last.failure : last.error) ?? "" };
  });
  // What the run tries again, until it works or another target is tapped.
  const trouble = $derived.by((): string | null => {
    const last = running ? live.app.sequence?.events.at(-1) : null;
    return last && (last.kind === "failed" || last.kind === "recovery") ? last.message : null;
  });
  // Why the list's run ended by itself.
  const ended = $derived(isTourRun(run) && !running && run?.outcome === "failed" ? run.error : null);

  const standing = $derived.by((): { tone: Tone; text: string } | null => {
    if (!following) return null;
    if (stacks) {
      if (!running) return { tone: "neutral", text: n.stopped };
      if (run?.state === "paused") return { tone: "warning", text: t.session.states.paused };
      if (trouble !== null) return { tone: "warning", text: n.retrying };
      if (run?.step?.kind === "expose") return { tone: "ok", text: n.stacking };
      if (run?.target !== following.target) return { tone: "warning", text: n.waiting };
      return { tone: "accent", text: n.going };
    }
    if (going) return { tone: "accent", text: n.going };
    if (marking) return { tone: "accent", text: n.marking };
    if (measured) return { tone: "ok", text: n.inEyepiece };
    if (!arrival?.there) return { tone: arrival ? "error" : "neutral", text: n.notCentred };
    return { tone: "ok", text: eyepiece ? n.inEyepiece : n.inCamera };
  });

  // -- The eyepiece ---------------------------------------------------------------------

  const profile = $derived(live.app.equipment?.active ?? null);
  const eyepiece = $derived(profile ? (live.app.eyepiece?.[profile] ?? null) : null);
  // Brought there by hand and measured since.
  const measured = $derived(!!following && !!eyepiece && Date.parse(eyepiece.marked) > Date.parse(following.since));
  const mount = $derived(live.app.mount ?? null);
  let markJob = $state<string | null>(null);
  const markFailed = $derived.by(() => {
    const job = markJob ? live.app.jobs?.[markJob] : null;
    return job?.state === "failed" ? (job.error ?? n.markFailed) : null;
  });

  function mark(): void {
    if (!target) return;
    const what = target.body ? { body: target.body } : { ra: target.ra, dec: target.dec };
    void act("mark", async () => {
      markJob = await markEyepiece({ name: target.name, ...what });
    });
  }

  // -- Actions --------------------------------------------------------------------------

  let busy = $state<string | null>(null);
  let error = $state("");

  async function act(what: string, call: () => Promise<unknown>): Promise<void> {
    busy = what;
    error = "";
    try {
      await call();
    } catch (e) {
      error = errorText(e, t);
    } finally {
      busy = null;
    }
  }

  const go = (one: TourTarget): void => {
    markJob = null;
    void act(one.id, async () => {
      await flush();
      await goTour(id, one.id);
    });
  };

  // -- Editing: each change is saved as it is made, in order, one on top of the other ----

  let editing = $state(false);
  let adding = $state(false);
  let notice = $state("");
  let saving = $state(0);
  let queue: Promise<void> = Promise.resolve();
  let typing: ReturnType<typeof setTimeout> | undefined;

  function edit(change: Partial<NightList>): void {
    if (list) draft = { ...($state.snapshot(list) as NightList), ...change };
  }
  function flush(): Promise<void> {
    clearTimeout(typing);
    typing = undefined;
    const next = draft;
    if (!next) return queue;
    saving += 1;
    queue = queue.then(async () => {
      try {
        await saveTour(next);
        error = "";
      } catch (e) {
        error = errorText(e, t);
        draft = null; // back to what the server has
      } finally {
        saving -= 1;
      }
    });
    return queue;
  }
  function save(change: Partial<NightList>): void {
    edit(change);
    void flush();
  }
  // Typed numbers are saved when the typing stops: each save of the current target's
  // starts it again.
  function change(one: TourTarget, fields: Partial<TourTarget>): void {
    edit({ targets: targets.map((other) => (other.id === one.id ? { ...other, ...fields } : other)) });
    clearTimeout(typing);
    typing = setTimeout(() => void flush(), 1000);
  }
  $effect(() => {
    if (!draft || saving || typing !== undefined) return;
    if (stored && sameList(draft, stored)) {
      draft = null;
      return;
    }
    const timer = setTimeout(() => (draft = null), 3000);
    return () => clearTimeout(timer);
  });
  onDestroy(() => {
    if (typing !== undefined) void flush();
  });

  function add(one: Omit<TourTarget, "id">): void {
    const last = targets.at(-1);
    const settings = { exposure: last?.exposure ?? DEFAULT_EXPOSURE, gain: last?.gain ?? null, filter: last?.filter ?? null };
    save({ targets: [...targets, { ...settings, ...one, id: newId(targets.map((other) => other.id)) }] });
  }

  function download(): void {
    if (!list) return;
    const url = URL.createObjectURL(new Blob([exportList($state.snapshot(list) as NightList)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `NOCS_${list.night}.json`;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }

  let picker = $state<HTMLInputElement>();
  async function load(): Promise<void> {
    const file = picker?.files?.[0];
    if (!file || !list) return;
    const found = importTargets(await file.text(), list, newId);
    if (picker) picker.value = "";
    notice = found ? n.imported(found.targets.length, found.left) : n.notAList;
    if (found?.targets.length) save({ targets: [...targets, ...found.targets] });
  }
</script>

<div class="page">
  <a class="back" href={href({ screen: "nights" })}><Icon name="chevronLeft" />{n.title}</a>
  {#if !list}
    <EmptyState icon="visits" title={n.gone} body={owner ? n.goneBody : n.ownerOnly} />
  {:else}
    <header>
      <div>
        <h1>{formatNight(list.night, locale)}</h1>
        <p class="muted">{list.name ? `${list.name} · ` : ""}{n.modes[list.mode ?? "stack"]}</p>
      </div>
      <Button onclick={() => {
        if (editing) void flush();
        editing = !editing;
      }}>{editing ? t.sequence.row.done : n.edit}</Button>
    </header>

    {#if following && target}
      <section class="now" aria-label={n.now}>
        <div class="title">
          <h2>{name(target)}</h2>
          {#if standing}<span role="status"><Chip tone={standing.tone}>{standing.text}</Chip></span>{/if}
        </div>
        {#if soon !== null}<Banner icon="alert" tone="warning">{n.setsSoon(soon)}</Banner>{/if}
        {#if stacks && trouble}<Banner icon="alert" tone="warning">{trouble}</Banner>{/if}
        {#if !stacks && !going && !measured && arrival?.why}<Banner icon="alert" tone="error">{arrival.why}</Banner>{/if}
        {#if stacks}
          {#if picture}
            <img src={picture.url} width={picture.width} height={picture.height} alt={n.stackOf(name(target))} />
          {/if}
          {#if stack}<p class="muted">{t.stack.frames(stack.frames)} · {formatDuration(stack.exposure)}</p>{/if}
        {:else}
          {#if mount && !going}
            <p class="muted">{eyepiece ? n.adjust : n.teach}</p>
            <MountPad {mount} compact narrow disabled={mount.parked || mountJob !== null} />
            <Button wide variant={eyepiece ? "secondary" : "primary"} busy={busy === "mark" || marking} disabled={mountJob !== null} onclick={mark}>
              <Icon name="eye" size={20} />{n.mark}
            </Button>
            {#if markFailed}<Banner icon="alert" tone="error">{markFailed}</Banner>{/if}
          {/if}
          {#if eyepiece}
            <p class="muted small">
              {n.marked(eyepiece.target ?? "—", formatTime(eyepiece.marked, locale))}
              <button type="button" class="link" onclick={() => void act("forget", forgetEyepiece)}>{n.forget}</button>
            </p>
          {/if}
        {/if}
        <Button wide busy={busy === "stop"} onclick={() => void act("stop", stopTour)}><Icon name="stop" size={20} />{n.stop}</Button>
      </section>
    {:else if stacks && ended}
      <Banner icon="alert" tone="error">{n.ended(ended)}</Banner>
    {/if}
    {#if error}<Banner icon="alert" tone="error">{error}</Banner>{/if}

    {#if !targets.length}
      <EmptyState icon="visits" title={t.planView.empty} body={n.noTargets} />
    {/if}
    <ol>
      {#each targets as one, i (one.id)}
        {@const how = up(i)}
        {@const away = tonight && !one.body && (how?.state === "down" || how?.state === "later")}
        <li class:current={one.id === following?.target} class:away>
          {#if editing}
            <div class="row">
              <span class="text">
                <span class="name">{name(one)}</span>
                {#if how}<span class="muted small">{upText(how)}</span>{/if}
              </span>
              <Button variant="text" disabled={i === 0} label={t.planView.up} onclick={() => save({ targets: moved(targets, i, -1) })}><Icon name="up" size={20} /></Button>
              <Button variant="text" disabled={i === targets.length - 1} label={t.planView.down} onclick={() => save({ targets: moved(targets, i, 1) })}><Icon name="down" size={20} /></Button>
              <Button variant="text" disabled={one.id === following?.target} label={n.remove(name(one))} onclick={() => save({ targets: targets.filter((other) => other.id !== one.id) })}><Icon name="close" size={20} /></Button>
            </div>
            {#if stacks}
              <div class="settings">
                <NumberField
                  label={n.exposure}
                  unit="s"
                  min={0.1}
                  max={600}
                  bind:value={() => one.exposure ?? DEFAULT_EXPOSURE, (value) => value !== null && value > 0 && value <= 600 && value !== one.exposure && change(one, { exposure: value })} />
                <NumberField
                  label={t.visits.gain}
                  hint={n.gainHint}
                  min={0}
                  max={10000}
                  bind:value={() => one.gain ?? null, (value) => value !== (one.gain ?? null) && change(one, { gain: value })} />
              </div>
            {/if}
          {:else}
            <button type="button" class="row go" disabled={!owner || (busy !== null && busy !== "save") || away} aria-current={one.id === following?.target} onclick={() => go(one)}>
              <span class="rank mono">{#if one.visited}<Icon name="check" size={18} />{:else}{i + 1}{/if}</span>
              <span class="text">
                <span class="name">{name(one)}</span>
                <span class="muted small">{how ? upText(how) : ""}</span>
              </span>
              {#if busy === one.id}<span class="muted small">{n.going}</span>{:else}<Icon name="mount" size={20} />{/if}
            </button>
          {/if}
        </li>
      {/each}
    </ol>

    {#if owner && (editing || !targets.length)}
      <Button variant="primary" onclick={() => (adding = true)}><Icon name="plus" size={20} />{t.planView.addTarget}</Button>
      {#if stacks}
        <Toggle label={t.sequence.guiding} checked={list.guide ?? false} onchange={(on) => save({ guide: on, dither_every: on ? 10 : null })} />
        <Toggle label={n.keepFrames} hint={n.keepFramesHint} checked={list.keep_frames ?? false} onchange={(on) => save({ keep_frames: on })} />
        {#if running}<p class="muted small">{n.nextStart}</p>{/if}
      {/if}
      <div class="files">
        <Button disabled={!targets.length} onclick={download}><Icon name="download" size={20} />{n.export}</Button>
        <Button onclick={() => picker?.click()}><Icon name="up" size={20} />{n.import}</Button>
        <input bind:this={picker} type="file" accept=".json,application/json" hidden onchange={() => void load()} />
      </div>
      {#if notice}<p class="muted" role="status">{notice}</p>{/if}
      <ConfirmButton label={n.delete} confirmLabel={n.deleteConfirm} disabled={following !== null} onconfirm={() => void act("delete", async () => {
        await deleteTour(id);
        router.go({ screen: "nights" });
      })} />
    {/if}
  {/if}
</div>

{#if adding && list}
  <AddTargets bodies={!stacks} {targets} onadd={add} onclose={() => (adding = false)} />
{/if}

<style>
  .page {
    display: flex;
    flex-direction: column;
    gap: var(--space-4);
    padding-top: var(--space-2);
  }
  .back {
    display: inline-flex;
    align-items: center;
    align-self: flex-start;
    gap: var(--space-1);
    min-height: var(--touch);
    color: var(--accent);
    text-decoration: none;
  }
  header,
  .title {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
  }
  h1,
  h2,
  p {
    margin: 0;
  }
  h1 {
    font-size: 28px;
    line-height: 34px;
  }
  h2 {
    font-size: 20px;
    line-height: 26px;
  }
  .small {
    font-size: 13px;
    line-height: 18px;
  }
  .now {
    display: flex;
    flex-direction: column;
    gap: var(--space-3);
    padding: var(--space-4);
    border: 1px solid var(--accent);
    background: var(--surface);
  }
  img {
    display: block;
    width: 100%;
    height: auto;
  }
  ol {
    list-style: none;
    margin: 0;
    padding: 0;
    border-top: 1px solid var(--line);
  }
  li {
    border-bottom: 1px solid var(--line);
  }
  li:first-child:last-child {
    border-top: 0;
  }
  .row {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    width: 100%;
    min-height: 64px;
    padding: var(--space-2) 0;
  }
  .go {
    padding: var(--space-2);
    border: 0;
    background: transparent;
    color: var(--text);
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .go:disabled {
    cursor: default;
  }
  .current .go {
    background: color-mix(in srgb, var(--accent) var(--tint), var(--surface));
  }
  .rank {
    width: 2em;
    color: var(--muted);
    text-align: center;
  }
  .text {
    display: flex;
    flex: 1;
    flex-direction: column;
    min-width: 0;
  }
  .name {
    font-size: 17px;
    font-weight: 600;
    overflow-wrap: anywhere;
  }
  .away .name {
    color: var(--muted);
  }
  .settings {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: var(--space-3);
    padding-bottom: var(--space-3);
  }
  .files {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-3);
  }
  .link {
    min-height: var(--touch);
    padding: 0 var(--space-1);
    border: 0;
    background: transparent;
    color: var(--accent);
    font: inherit;
    cursor: pointer;
  }
</style>
