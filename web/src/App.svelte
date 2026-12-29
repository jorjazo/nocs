<script lang="ts">
  // Shell: decides from /api/auth whether to show first run, pairing or the
  // app, keeps the state channel open while allowed, and lays out the tabs.
  import Banner from "./components/Banner.svelte";
  import Button from "./components/Button.svelte";
  import EmptyState from "./components/EmptyState.svelte";
  import NavBar from "./components/NavBar.svelte";
  import { reportClock } from "./lib/api";
  import { auth } from "./lib/auth.svelte";
  import { errorText } from "./lib/errors";
  import { formatDuration, setTimeZone } from "./lib/format";
  import { i18n } from "./lib/i18n";
  import { pageWidth } from "./lib/layout";
  import { live } from "./lib/live.svelte";
  import { prefs } from "./lib/prefs.svelte";
  import { router } from "./lib/router.svelte";
  import { isWorkView, workingView } from "./lib/sequence";
  import { boxSetup } from "./lib/setup.svelte";
  import { keepAwake } from "./lib/wakelock";
  import AuthScreen from "./screens/AuthScreen.svelte";
  import BoxSetup from "./screens/BoxSetup.svelte";
  import Dev from "./screens/dev/Dev.svelte";
  import Focus from "./screens/focus/Focus.svelte";
  import FocusCalibration from "./screens/focus/Calibration.svelte";
  import Guiding from "./screens/guiding/Guiding.svelte";
  import Polar from "./screens/polar/Polar.svelte";
  import Flats from "./screens/flats/Flats.svelte";
  import Explore from "./screens/explore/Explore.svelte";
  import Video from "./screens/video/Video.svelte";
  import Plan from "./screens/plan/Plan.svelte";
  import Night from "./screens/night/Night.svelte";
  import Nights from "./screens/night/Nights.svelte";
  import PlanEditor from "./screens/plan/PlanEditor.svelte";
  import AddTarget from "./screens/plan/AddTarget.svelte";
  import PromptDialog from "./screens/sequence/PromptDialog.svelte";
  import SequenceEditor from "./screens/sequence/SequenceEditor.svelte";
  import SequenceScreen from "./screens/sequence/Sequence.svelte";
  import TargetDetail from "./screens/plan/TargetDetail.svelte";
  import ProfileEditor from "./screens/ProfileEditor.svelte";
  import Rig from "./screens/Rig.svelte";
  import SiteEditor from "./screens/SiteEditor.svelte";
  import Report from "./screens/session/Report.svelte";
  import Session from "./screens/session/Session.svelte";
  import Tonight from "./screens/tonight/Tonight.svelte";
  import Visits from "./screens/visits/Visits.svelte";

  const t = $derived(i18n.t);
  void auth.refresh();

  const role = $derived(auth.status?.role ?? null);
  const view = $derived.by(() => {
    const status = auth.status;
    if (!status) return auth.error ? "unreachable" : "loading";
    if (status.setup_required) return "setup";
    if (status.role === null || (auth.wantsPair && status.role !== "owner")) return "pair";
    return "app";
  });

  // The state channel is open whenever this client may watch.
  $effect(() => {
    if (role) live.start(role);
    else live.stop();
  });
  // Revoked (4401): ask where we stand and show pairing; never retry blindly.
  $effect(() => {
    if (live.status === "revoked") void auth.onRevoked();
  });
  // Handshakes refused or failing: maybe this device lost its pairing.
  $effect(() => {
    if (live.failures > 0) void auth.refresh();
  });

  // Every time the state channel opens, the owner's device reports its clock:
  // the server corrects its own timestamps when the Pi's is off, and sets the
  // mount's (ADR 0015). Observers may not.
  $effect(() => {
    if (live.status === "open" && auth.owner) void reportClock().catch(() => {});
  });
  const clock = $derived(live.app.clock ?? null);

  // Times show in the active site's time zone (ADR 0052): the screens are drawn again
  // when it changes, which is when the site does.
  const zone = $derived.by(() => {
    const sites = live.app.sites;
    return sites?.active ? (sites.saved[sites.active]?.zone ?? null) : null;
  });
  $effect.pre(() => setTimeZone(zone));

  // Phones suspend pages; reconnect as soon as the page is visible again.
  $effect(() => {
    const wake = () => {
      if (document.visibilityState === "visible") live.wake();
    };
    document.addEventListener("visibilitychange", wake);
    return () => document.removeEventListener("visibilitychange", wake);
  });

  $effect(() => (prefs.awake ? keepAwake() : undefined));

  const offline = $derived(live.synced && live.status !== "open");
  // On the appliance, setting the access point goes before anything else (ADR 0028);
  // the flow stays up after saving until its instructions are read.
  const setupBox = $derived(
    auth.owner && (live.app.network?.set_up === false || boxSetup.done !== null),
  );
  // How wide the page grows: Explore edge to edge, Session in columns on a PC.
  const width = $derived(pageWidth(router.route));

  // Explore, Sequences, Plan and Video exclude each other: while one works, going to
  // another leads to the one that works.
  const working = $derived(live.synced ? workingView(live.app.sequence?.run, live.app.jobs) : null);
  $effect(() => {
    const screen = router.route.screen;
    if (isWorkView(screen) && working && working !== screen) {
      router.go({ screen: working });
    }
  });
</script>

{#if view === "loading"}
  <p class="splash muted" role="status">{t.boot.loading}</p>
{:else if view === "unreachable"}
  <main class="standalone">
    <EmptyState icon="offline" title={t.boot.unreachable} body={auth.error?.network ? t.boot.unreachableBody : errorText(auth.error, t)}>
      {#snippet action()}
        <Button variant="primary" onclick={() => auth.refresh()}>{t.boot.retry}</Button>
      {/snippet}
    </EmptyState>
  </main>
{:else if view === "setup" || view === "pair"}
  <AuthScreen mode={view} />
{:else if setupBox}
  <BoxSetup />
{:else}
  <!-- Drawn again in another time zone when the active site changes (ADR 0052). -->
  {#key zone}
    {#if role === "observer"}
      <!-- Someone watching without pairing sees the Visitors view, and nothing else. -->
      <main class="content full alone">
        {#if offline}
          <div class="banner"><Banner icon="offline" tone="warning">{t.link.offline}</Banner></div>
        {/if}
        <Visits />
      </main>
    {:else if router.route.screen === "focus"}
      <!-- Guided flows take the whole screen, without the tabs (docs/ux.md §1). -->
      <Focus {offline} />
    {:else if router.route.screen === "focus-calibration"}
      <FocusCalibration {offline} />
    {:else if router.route.screen === "guiding"}
      <Guiding {offline} />
    {:else if router.route.screen === "polar"}
      <Polar {offline} />
    {:else if router.route.screen === "flats"}
      <Flats {offline} night={router.route.night} />
    {:else}
      <NavBar />
      <main class="content" class:full={width === "full"} class:wide={width === "wide"}>
        {#if offline}
          <div class="banner"><Banner icon="offline" tone="warning">{t.link.offline}</Banner></div>
        {/if}
        {#if clock?.corrected && clock.offset !== null}
          <div class="banner">
            <Banner icon="alert" tone="warning">
              {clock.offset > 0 ? t.clock.behind(formatDuration(clock.offset)) : t.clock.ahead(formatDuration(clock.offset))}
            </Banner>
          </div>
        {/if}
        {#if router.route.screen === "rig"}
          <Rig />
        {:else if router.route.screen === "explore"}
          <Explore />
        {:else if router.route.screen === "video"}
          <Video />
        {:else if router.route.screen === "session"}
          <Session />
        {:else if router.route.screen === "dev"}
          <Dev />
        {:else if router.route.screen === "tonight"}
          <Tonight />
        {:else if router.route.screen === "plan"}
          <Plan />
        {:else if router.route.screen === "report"}
          {#key router.route.id}<Report id={router.route.id} />{/key}
        {:else if router.route.screen === "sequence"}
          <SequenceScreen />
        {:else if router.route.screen === "sequence-edit"}
          <SequenceEditor />
        {:else if router.route.screen === "visits"}
          <Visits />
        {:else if router.route.screen === "nights"}
          <Nights />
        {:else if router.route.screen === "night"}
          {#key router.route.id}<Night id={router.route.id} />{/key}
        {:else if router.route.screen === "plan-edit"}
          <PlanEditor />
        {:else if router.route.screen === "plan-add"}
          <AddTarget />
        {:else if router.route.screen === "plan-new"}
          <TargetDetail />
        {:else if router.route.screen === "target"}
          {#key router.route.id}<TargetDetail object={router.route.id} />{/key}
        {:else if router.route.screen === "plan-target"}
          {#key router.route.id}<TargetDetail target={router.route.id} />{/key}
        {:else if router.route.screen === "profile"}
          {#key router.route.id}<ProfileEditor id={router.route.id} />{/key}
        {:else if router.route.screen === "site"}
          {#key router.route.id}<SiteEditor id={router.route.id} />{/key}
        {/if}
      </main>
    {/if}
    <PromptDialog />
  {/key}
{/if}

<style>
  .splash {
    display: grid;
    place-items: center;
    min-height: 100dvh;
  }
  .standalone {
    padding: 0 var(--margin);
  }
  .content {
    max-width: var(--page-width);
    margin: 0 auto;
    padding: env(safe-area-inset-top) var(--margin) calc(var(--tabbar-height) + env(safe-area-inset-bottom) + var(--space-6));
  }
  .banner {
    position: sticky;
    top: var(--space-2);
    z-index: 5;
    margin-top: var(--space-3);
  }
  .full {
    max-width: none;
    padding: 0 0 calc(var(--tabbar-height) + env(safe-area-inset-bottom));
  }
  .full .banner {
    margin: 0;
    padding: var(--space-2) var(--margin) 0;
  }
  .alone {
    padding: 0;
  }
  @media (min-width: 768px) {
    .content.alone {
      margin-left: 0;
    }
    .content {
      padding: var(--space-4) var(--space-8) var(--space-8);
      margin-left: max(var(--rail-width), calc((100vw - var(--page-width)) / 2));
      margin-right: auto;
    }
    .full {
      padding: 0;
      margin-left: var(--rail-width);
    }
  }
  /* A PC's screen: screens laid out in columns take its width (docs/ux.md §5). */
  @media (min-width: 1200px) {
    .wide {
      max-width: var(--page-width-wide);
      margin-left: max(var(--rail-width), calc((100vw - var(--page-width-wide)) / 2));
    }
  }
</style>
