<script lang="ts">
  // Visitors (#/visits): the night's image for people watching it, and the only view
  // of a device that is not paired when the owner lets others watch. The image (the
  // live stack or the last capture, each visitor's choice; the Video view's stream
  // while it runs), what it is of, how it was taken, the temperature and humidity,
  // and a JPEG of it to keep. Night mode is there, off unless the visitor turns it on.
  import { untrack } from "svelte";
  import Banner from "../../components/Banner.svelte";
  import Button from "../../components/Button.svelte";
  import Chip, { type Tone } from "../../components/Chip.svelte";
  import ImageScreen from "../../components/ImageScreen.svelte";
  import Icon from "../../components/Icon.svelte";
  import SegmentedControl from "../../components/SegmentedControl.svelte";
  import ThemeButton from "../../components/ThemeButton.svelte";
  import { auth } from "../../lib/auth.svelte";
  import { catalogObjects, plannedName } from "../../lib/catalog.svelte";
  import { exploreLayout } from "../../lib/explore.svelte";
  import { formatDecimal, formatDuration, formatPlain, formatTemperature, formatTime } from "../../lib/format";
  import { i18n } from "../../lib/i18n";
  import { live } from "../../lib/live.svelte";
  import { AroundMount } from "../../lib/pointed.svelte";
  import { ImageShare } from "../../lib/share.svelte";
  import { stackToShow, troubleOf } from "../../lib/night";
  import { stackView, type StackView } from "../../lib/stackview.svelte";
  import { objectName, objectSummary } from "../../lib/targets";
  import { separation } from "../../lib/sky/projection";
  import { followedBody, forecastHours, frameRadius, pointedAt, type Sky } from "../../lib/tonightcards";
  import type { CatalogObject, CurrentStack, PointedBody, TourCurrent } from "../../lib/types";
  import { VideoFrames } from "../../lib/videoframes.svelte";
  import { bodyName, bodySummary, showsVideo, videoFileName } from "../../lib/visits";
  import Viewer from "../explore/Viewer.svelte";

  const t = $derived(i18n.t);
  const v = $derived(t.visits);
  const locale = $derived(i18n.locale);

  let now = $state(Date.now());
  $effect(() => {
    const timer = setInterval(() => (now = Date.now()), 60_000);
    return () => clearInterval(timer);
  });

  // -- The image ---------------------------------------------------------------------

  const camera = $derived(live.app.cameras?.main_camera ?? null);
  const preview = $derived(camera?.preview ?? null);
  const stack = $derived(live.app.stack?.current ?? null);
  // Between two targets of a night's list the stack before stays on screen until the
  // next one has its first image.
  const tour = $derived(live.app.tour?.current ?? null);
  let before = $state.raw<CurrentStack | null>(null);
  $effect(() => {
    if (stack?.preview) before = stack;
    else if (!tour) before = null;
  });
  const onScreen = $derived(stackToShow(stack, before, tour));
  const stacked = $derived(onScreen?.preview ?? null);
  // The stack when the visitor asked for it and there is one, or when it is all there
  // is; else the last capture.
  const showStack = $derived(stacked !== null && (stackView.view === "stack" || preview === null));

  // The Video view's stream, at a visitor's pace, while it holds the camera (a new
  // exposure restarts the stream, not the job); once it stops, its last image stays
  // until a newer capture comes.
  const video = $derived(live.app.video ?? null);
  const videoOn = $derived(!!video?.job);
  const frames = new VideoFrames("/api/visit/video");
  $effect(() => frames.run(videoOn));
  $effect(() => frames.resync(video?.frame?.seq ?? null));
  $effect(() => () => frames.close());
  const lastCapture = $derived(camera?.last_frame?.time ?? null);
  let stopped = $state<{ capture: string | null } | null>(null);
  let wasOn = false;
  $effect(() => {
    const on = videoOn;
    untrack(() => {
      if (on) stopped = null;
      else if (wasOn) stopped = { capture: lastCapture };
      wasOn = on;
    });
  });
  const showVideo = $derived(showsVideo(videoOn, stopped, frames.url !== null, lastCapture));
  const videoFrame = $derived(video?.frame ?? null);
  // The image's size, from the state; the last one known once the stream stopped.
  let videoSize = $state<{ width: number; height: number; frameWidth: number; frameHeight: number } | null>(null);
  $effect(() => {
    if (videoFrame) {
      videoSize = {
        width: videoFrame.width,
        height: videoFrame.height,
        frameWidth: videoFrame.frame_width,
        frameHeight: videoFrame.frame_height,
      };
    }
  });

  const shown = $derived(
    showVideo
      ? frames.url
        ? { url: frames.url, width: videoSize?.width ?? 0, height: videoSize?.height ?? 0 }
        : null
      : showStack
        ? stacked
        : preview,
  );
  const kind = $derived(showVideo ? "video" : showStack ? "stack" : "frame");

  // -- What it is of -------------------------------------------------------------------

  const mount = $derived(live.app.mount ?? null);
  const radius = $derived(frameRadius(camera?.field));
  const at = $derived<Sky | null>(mount ? { ra: mount.ra_j2000, dec: mount.dec_j2000 } : null);
  const watch = new AroundMount();
  const stop = $derived(tour?.targets.find((target) => target.id === tour.target) ?? null);
  function stopName(target: TourCurrent["targets"][number]): string {
    return target.body ? bodyName(target.body, t) : plannedName(target, locale);
  }
  $effect(() => watch.look(at, radius, now, !!mount?.slewing, followedBody(mount)));
  const pointed = $derived(at ? pointedAt(at, radius, live.app.plan?.targets ?? [], watch.around) : null);
  const object = $derived.by((): { name: string; about: CatalogObject | null; body?: PointedBody } | null => {
    // A list's target is what it is of, whatever else is near; on the way to the next one,
    // the target of the stack still on screen. Not once the telescope was taken elsewhere.
    const shownOf = onScreen?.target;
    const of = tour?.mode === "stack" && shownOf ? tour.targets.find((target) => target.name === shownOf) : stop;
    if (of && of.ra !== null && of.dec !== null && (tour?.mode === "stack" || (at && separation(at, { ra: of.ra, dec: of.dec }) <= radius + 1))) {
      return { name: plannedName(of, locale), about: of.object ? catalogObjects.get(of.object) : null };
    }
    switch (pointed?.kind) {
      case "planned": {
        const about = pointed.target.object ? catalogObjects.get(pointed.target.object) : null;
        return { name: plannedName(pointed.target, locale), about };
      }
      case "body":
        return { name: bodyName(pointed.body.name, t), about: null, body: pointed.body };
      case "catalog":
        return { name: objectName(pointed.object, locale), about: pointed.object };
      default:
        return null;
    }
  });
  const size = $derived.by(() => {
    const about = object?.about;
    if (!about?.major_axis) return null;
    const major = formatDecimal(about.major_axis, locale, about.major_axis < 10 ? 1 : 0);
    return about.minor_axis ? `${major}′ × ${formatDecimal(about.minor_axis, locale, about.minor_axis < 10 ? 1 : 0)}′` : `${major}′`;
  });

  // -- How it was taken --------------------------------------------------------------

  const taken = $derived.by((): { label: string; value: string }[] => {
    if (showVideo) {
      if (!video) return [];
      const filter = live.app.filter_wheel?.filter ?? null;
      return [
        { label: v.frameExposure, value: `${formatPlain(video.exposure * 1000, locale, 1)} ms` },
        ...(video.gain !== null ? [{ label: v.gain, value: formatPlain(video.gain, locale) }] : []),
        ...(videoSize ? [{ label: v.size, value: `${videoSize.frameWidth} × ${videoSize.frameHeight}` }] : []),
        ...(video.fps !== null && videoOn ? [{ label: v.fps, value: formatDecimal(video.fps, locale, 0) }] : []),
        ...(filter ? [{ label: v.filter, value: filter }] : []),
      ];
    }
    if (showStack && onScreen) {
      const { frames, exposure, setup, filter } = onScreen;
      return [
        { label: v.frames, value: formatPlain(frames, locale) },
        { label: v.totalTime, value: formatDuration(exposure) },
        { label: v.exposure, value: `${formatPlain(setup.exposure, locale)} s` },
        ...(setup.gain !== null ? [{ label: v.gain, value: formatPlain(setup.gain, locale) }] : []),
        ...(filter ? [{ label: v.filter, value: filter }] : []),
      ];
    }
    const last = camera?.last_frame ?? null;
    if (!camera || !preview) return [];
    const filter = live.app.filter_wheel?.filter ?? null;
    return [
      ...(last ? [{ label: v.exposure, value: `${formatPlain(last.exposure, locale)} s` }] : []),
      ...(camera.gain !== null ? [{ label: v.gain, value: formatPlain(camera.gain, locale) }] : []),
      ...(filter ? [{ label: v.filter, value: filter }] : []),
      ...(last ? [{ label: v.at, value: formatTime(last.time, locale) }] : []),
    ];
  });

  const takenLabel = $derived(showVideo ? v.videoTaken : showStack ? v.stackTaken : v.frameTaken);

  // What is happening, over the image: live, recording, stopped, the mount moving.
  const chips = $derived.by((): { text: string; tone: Tone }[] => {
    const list: { text: string; tone: Tone }[] = [];
    if (showVideo && frames.url) {
      if (video?.streaming) list.push({ text: v.live, tone: "error" });
      else if (!videoOn) list.push({ text: v.stopped, tone: "neutral" });
      if (video?.recording) list.push({ text: v.recording, tone: "accent" });
    }
    const run = live.app.sequence?.run;
    const held = run?.state === "paused" || troubleOf(live.app.sequence?.events ?? []) !== null;
    if (stop && tour?.mode === "stack" && !mount?.slewing && !stack?.preview && held) {
      list.push({ text: v.moment, tone: "warning" }); // clouds, or a pause: it goes nowhere yet
    } else if (stop && (mount?.slewing || (tour?.mode === "stack" && !stack?.preview))) {
      list.push({ text: v.goingTo(stopName(stop)), tone: "warning" });
    } else if (mount?.slewing) list.push({ text: v.slewing, tone: "warning" });
    return list;
  });

  // -- The night's air -------------------------------------------------------------

  const weather = $derived(live.app.weather ?? null);
  const forecast = $derived(live.app.forecast ?? null);
  // The sensor's reading, else the forecast's hour now.
  const air = $derived.by((): { temperature: number | null; humidity: number | null; forecast: boolean } | null => {
    if (weather && (weather.temperature !== null || weather.humidity !== null)) {
      return { temperature: weather.temperature, humidity: weather.humidity, forecast: false };
    }
    const hour = forecast ? forecastHours(forecast.hours, now, now + 3600_000)[0] : undefined;
    return hour ? { temperature: hour.temperature, humidity: hour.humidity, forecast: true } : null;
  });

  // -- Download ----------------------------------------------------------------------

  // Fetched here (not a plain link) so that the visitor sees it being made, and why it
  // could not be: a 26 MP picture takes the box a few seconds.
  let downloading = $state(false);
  // The same picture for the phone's share sheet, where the browser has one (HTTPS).
  const sharing = new ImageShare();
  $effect(() => () => sharing.forget());
  // A picture kept for a second tap is not of what the view goes on to (the state
  // changes all the time: only these two count).
  let subject: { kind: string; name: string | null } | null = null;
  $effect(() => {
    const next = { kind, name: object?.name ?? null };
    if (subject && (next.kind !== subject.kind || (subject.name !== null && next.name !== subject.name))) sharing.forget();
    subject = next;
  });
  let failed = $state("");

  // A video image is the one on screen, which the page has: nothing to ask the box.
  function save(url: string, name: string): void {
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    document.body.append(link);
    link.click();
    link.remove();
  }

  // The picture on screen as a file; null once `failed` says why there is none.
  async function picture(): Promise<File | null> {
    const type = "image/jpeg";
    failed = "";
    if (kind === "video") {
      return frames.blob && new File([frames.blob], videoFileName(object?.name ?? null, new Date()), { type });
    }
    const asked = kind;
    // The box let go of the stack of the target before: the picture on screen is what is
    // left of it, in this browser.
    const kept = asked === "stack" && !stack?.preview ? stacked?.url : null;
    try {
      const response = await (kept
        ? fetch(kept, { credentials: "same-origin", cache: "force-cache" })
        : fetch(`/api/visit/${asked}.jpg`, { credentials: "same-origin" }));
      if (!response.ok) {
        failed = { 401: v.closed, 404: v.notReady, 502: v.unreachable }[response.status] ?? v.failed;
        return null;
      }
      const blob = await response.blob();
      const named = /filename="([^"]+)"/.exec(response.headers.get("content-disposition") ?? "")?.[1];
      return new File([blob], named ?? `NOCS_${asked}.jpg`, { type });
    } catch {
      failed = v.unreachable;
      return null;
    }
  }

  async function download(): Promise<void> {
    downloading = true;
    try {
      const file = await picture();
      if (!file) return;
      // A URL of its own: the viewer's goes as soon as the next image comes.
      const url = URL.createObjectURL(file);
      save(url, file.name);
      setTimeout(() => URL.revokeObjectURL(url), 60_000);
    } finally {
      downloading = false;
    }
  }

  async function share(): Promise<void> {
    try {
      await sharing.share(picture);
    } catch {
      failed = t.sharing.failed;
    }
  }

  // -- Layout ----------------------------------------------------------------------

  const portrait = $derived(exploreLayout.orientation === "portrait");
  const sheetOpen = $derived(portrait && exploreLayout.open("panel"));
  let expanded = $state(false);
  const observer = $derived(auth.status?.role === "observer");
</script>

<svelte:window
  onkeydown={(event) => {
    if (event.key === "Escape" && expanded && !document.querySelector("dialog[open]")) expanded = false;
  }} />

<h1 class="visually-hidden">{v.title}</h1>

<ImageScreen
  {portrait}
  {expanded}
  alone={observer}
  {sheetOpen}
  stageLabel={v.image}
  panelLabel={v.about}
  openLabel={v.open}
  closeLabel={v.close}
  ontogglesheet={() => exploreLayout.toggle("panel")}>
  {#snippet image()}
    <Viewer
      url={shown?.url ?? null}
      width={shown?.width ?? 0}
      height={shown?.height ?? 0}
      label={showVideo ? v.videoLabel : showStack ? v.stackLabel : v.frameLabel}
      reticle={false}
      ontap={() => (expanded = !expanded)}>
      {#snippet empty()}
        <div class="waiting">
          <Icon name={showVideo ? "video" : "camera"} size={32} />
          <p class="heading">{showVideo ? v.videoWaiting : v.waiting}</p>
          <p class="muted">{showVideo ? v.videoWaitingBody : v.waitingBody}</p>
        </div>
      {/snippet}
      {#if chips.length}
        <div class="chips" aria-live="polite">
          {#each chips as chip (chip.text)}
            <Chip tone={chip.tone}>{chip.text}</Chip>
          {/each}
        </div>
      {/if}
    </Viewer>
  {/snippet}
  {#snippet body()}
    <div class="top">
      <h2>{object?.name ?? v.title}</h2>
      <ThemeButton />
    </div>
    {#if object?.about}
      <p class="muted">
        {objectSummary(object.about, t, locale)}{size ? ` · ${size}` : ""}
      </p>
    {:else if object?.body}
      <p class="muted">{bodySummary(object.body, t, locale)}</p>
    {/if}
    {#if object?.body?.name === "sun"}
      <p class="safety">{v.sunSafety}</p>
    {/if}
    {#if stacked && preview && !showVideo}
      <SegmentedControl
        label={v.show}
        options={[
          { value: "stack" as StackView, label: v.showStack },
          { value: "frame" as StackView, label: v.showFrame },
        ]}
        value={showStack ? "stack" : "frame"}
        onchange={(view) => stackView.set(view)} />
    {/if}
    {#if taken.length}
      <section aria-label={takenLabel}>
        <h3 class="label muted">{takenLabel}</h3>
        <dl class="facts">
          {#each taken as fact (fact.label)}
            <div>
              <dt class="muted">{fact.label}</dt>
              <dd>{fact.value}</dd>
            </div>
          {/each}
        </dl>
      </section>
    {/if}
    {#if tour && tour.targets.length > 1}
      <section aria-label={v.list}>
        <h3 class="label muted">{v.list}</h3>
        <ol class="stops">
          {#each tour.targets as target (target.id)}
            <li class:muted={target.visited && target.id !== tour.target} aria-current={target.id === tour.target ? "step" : undefined}>
              {stopName(target)}{target.id === tour.target ? ` · ${v.now}` : target.visited ? ` · ${v.seen}` : ""}
            </li>
          {/each}
        </ol>
      </section>
    {/if}
    {#if air}
      <section aria-label={v.air}>
        <h3 class="label muted">{air.forecast ? v.airForecast : v.air}</h3>
        <dl class="facts">
          <div>
            <dt class="muted">{v.temperature}</dt>
            <dd>{air.temperature === null ? "—" : formatTemperature(air.temperature, locale, 0)}</dd>
          </div>
          <div>
            <dt class="muted">{v.humidity}</dt>
            <dd>{air.humidity === null ? "—" : `${formatDecimal(air.humidity, locale, 0)} %`}</dd>
          </div>
        </dl>
      </section>
    {/if}
    {#if observer}
      <Banner icon="eye">
        {t.link.observer}
        {#snippet action()}
          <Button variant="text" onclick={() => (auth.wantsPair = true)}>{t.link.pair}</Button>
        {/snippet}
      </Banner>
    {/if}
  {/snippet}
  {#snippet dock()}
    {#if shown}
      {#if failed}<p class="caption error" role="alert">{failed}</p>{/if}
      <Button variant="primary" wide busy={downloading} onclick={() => void download()}>
        <Icon name="download" size={20} />
        {downloading ? v.making : showVideo ? v.downloadVideo : showStack ? v.downloadStack : v.downloadFrame}
      </Button>
      {#if sharing.supported}
        <Button wide busy={sharing.state === "getting"} onclick={() => void share()}>
          <Icon name="share" size={20} />
          {sharing.state === "getting" ? v.making : sharing.state === "ready" ? t.sharing.ready : t.sharing.share}
        </Button>
      {/if}
      <p class="caption muted">{showVideo ? v.downloadVideoHint : v.downloadHint}</p>
    {/if}
  {/snippet}
</ImageScreen>

<style>
  .waiting {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--space-2);
    text-align: center;
  }
  .waiting p {
    margin: 0;
  }
  .top {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: var(--space-3);
  }
  h2 {
    margin: 0;
    font-size: 20px;
    line-height: 26px;
    font-weight: 600;
    overflow-wrap: anywhere;
  }
  p {
    margin: 0;
  }
  .label {
    margin: 0 0 var(--space-1);
    font-size: 13px;
    line-height: 18px;
    font-weight: 400;
  }
  .facts {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(110px, 1fr));
    gap: var(--space-2) var(--space-3);
    margin: 0;
  }
  .facts div {
    display: flex;
    flex-direction: column;
    min-width: 0;
  }
  dt {
    font-size: 12px;
    line-height: 16px;
  }
  dd {
    margin: 0;
    font-size: 17px;
    line-height: 24px;
  }
  .stops {
    margin: 0;
    padding-left: 1.4em;
    font-size: 15px;
    line-height: 24px;
  }
  .stops [aria-current] {
    font-weight: 600;
  }
  .error {
    color: var(--error);
  }
  .safety {
    font-size: 13px;
    line-height: 18px;
    color: var(--warning);
  }
  .chips {
    position: absolute;
    top: var(--space-3);
    left: var(--space-3);
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-2);
    pointer-events: none;
  }
  .caption {
    font-size: 12px;
    line-height: 16px;
    text-align: center;
  }
</style>
