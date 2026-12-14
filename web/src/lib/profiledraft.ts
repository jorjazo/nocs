// A profile being edited on Profiles (docs/ux.md §7, "Profiles"): the draft the
// page edits, made from the saved profile and back into it, keeping whatever the
// page does not show; what each train gives (focal length, ratio, field, scale);
// and how a connection stands, device by device.

import type { Crop, DeviceConfig, Optics, Profile, Role, RoleState, SensorInfo } from "./types.ts";

export const DRAFT_ROLES: readonly Role[] = [
  "mount",
  "main_camera",
  "guide_camera",
  "focuser",
  "filter_wheel",
  "power",
  "weather",
];

export type OutputDraft = { label: string; feeds: Role[] };

export type DeviceDraft = {
  driver: string;
  // The INDI catalog's model chosen, only shown.
  model: string | null;
  device: string;
  port: string;
  // Main camera only.
  crop: Crop | null;
  // Power box only, by output id (dc:1).
  outputs: Record<string, OutputDraft>;
};

export type SweepDraft = { step: number | null; points: number | null; exposure: number | null; frames: number | null };

export type OpticsDraft = {
  telescope: string;
  focal_length: number | null;
  aperture: number | null;
  reducer: number | null;
  sweep: SweepDraft;
};

export type ProfileDraft = {
  name: string;
  devices: Partial<Record<Role, DeviceDraft>>;
  imaging: OpticsDraft;
  guiding: OpticsDraft;
  throughImaging: boolean;
  solveExposure: number | null;
  forecast: boolean;
};

export const REDUCERS: readonly number[] = [0.7, 0.8, 1, 2];

function opticsDraft(optics: Optics | null | undefined): OpticsDraft {
  const sweep = optics?.autofocus;
  return {
    telescope: optics?.telescope ?? "",
    focal_length: optics?.focal_length ?? null,
    aperture: optics?.aperture ?? null,
    reducer: optics?.reducer ?? null,
    sweep: {
      step: sweep?.step ?? null,
      points: sweep?.points ?? null,
      exposure: sweep?.exposure ?? null,
      frames: sweep?.frames ?? null,
    },
  };
}

export function emptyDevice(): DeviceDraft {
  return { driver: "", model: null, device: "", port: "", crop: null, outputs: {} };
}

export function draftOf(profile: Profile | null): ProfileDraft {
  const devices: Partial<Record<Role, DeviceDraft>> = {};
  for (const [role, config] of Object.entries(profile?.devices ?? {}) as [Role, DeviceConfig][]) {
    devices[role] = {
      driver: config.driver,
      model: config.model ?? null,
      device: config.device ?? "",
      port: config.port ?? "",
      crop: config.crop ?? null,
      outputs: Object.fromEntries(
        Object.entries(config.outputs ?? {}).map(([id, output]) => [
          id,
          { label: output.label ?? "", feeds: [...(output.feeds ?? [])] },
        ]),
      ),
    };
  }
  return {
    name: profile?.name ?? "",
    devices,
    imaging: opticsDraft(profile?.imaging),
    guiding: opticsDraft(profile?.guiding),
    throughImaging: profile?.guiding_through_imaging ?? false,
    solveExposure: profile?.solving?.exposure ?? null,
    forecast: profile?.forecast?.provider === "open-meteo",
  };
}

// The same edits, whatever order the fields were touched in.
export function sameDraft(a: ProfileDraft, b: ProfileDraft): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

// What is wrong with the draft, as keys the page words; none when it can be saved.
export type DraftProblem =
  | { kind: "name" }
  | { kind: "driver"; role: Role }
  | { kind: "sweep"; train: "imaging" }
  | { kind: "optics"; train: "imaging" | "guiding" };

export function draftProblem(draft: ProfileDraft): DraftProblem | null {
  if (!draft.name.trim()) return { kind: "name" };
  for (const role of DRAFT_ROLES) {
    const device = draft.devices[role];
    if (device && !device.driver) return { kind: "driver", role };
  }
  const { sweep } = draft.imaging;
  const anySweep = sweep.points !== null || sweep.exposure !== null || sweep.frames !== null;
  if (sweep.step === null && anySweep) return { kind: "sweep", train: "imaging" };
  // A train's other fields mean nothing without its focal length.
  for (const train of ["imaging", "guiding"] as const) {
    const optics = draft[train];
    if (train === "guiding" && draft.throughImaging) continue;
    const anyOptics = optics.telescope.trim() !== "" || optics.aperture !== null || optics.reducer !== null;
    if (optics.focal_length === null && (anyOptics || (train === "imaging" && sweep.step !== null))) {
      return { kind: "optics", train };
    }
  }
  return null;
}

function opticsOf(draft: OpticsDraft, previous: Optics | null | undefined, sweep: boolean): Optics | null {
  if (draft.focal_length === null) return null;
  const optics: Optics = {
    ...previous,
    telescope: draft.telescope.trim() || null,
    focal_length: draft.focal_length,
    aperture: draft.aperture,
    reducer: draft.reducer ?? 1,
  };
  if (sweep) {
    const { step, points, exposure, frames } = draft.sweep;
    optics.autofocus =
      step === null
        ? null
        : {
            step,
            ...(points !== null ? { points } : {}),
            ...(exposure !== null ? { exposure } : {}),
            ...(frames !== null ? { frames } : {}),
          };
  }
  return optics;
}

// The profile to save: the draft over the profile as it was saved, so that what the
// page does not edit (a site's horizon one day, the guide train's sweep) survives it.
export function profileOf(draft: ProfileDraft, original: Profile | null, defaultSolve: number): Profile {
  const devices: Record<string, DeviceConfig> = {};
  for (const role of DRAFT_ROLES) {
    const device = draft.devices[role];
    if (!device) continue;
    const config: DeviceConfig = {
      ...original?.devices?.[role],
      driver: device.driver,
      model: device.model,
      device: device.device.trim() || null,
      port: device.port || null,
    };
    if (role === "main_camera") config.crop = device.crop === "full" ? null : device.crop;
    if (role === "power") {
      const outputs = Object.entries(device.outputs)
        .map(([id, output]) => {
          const label = output.label.trim();
          return [id, { ...(label ? { label } : {}), ...(output.feeds.length ? { feeds: output.feeds } : {}) }] as const;
        })
        .filter(([, output]) => Object.keys(output).length > 0);
      config.outputs = outputs.length > 0 ? Object.fromEntries(outputs) : null;
    }
    devices[role] = config;
  }
  return {
    ...original,
    name: draft.name.trim(),
    devices,
    imaging: opticsOf(draft.imaging, original?.imaging, true),
    guiding: opticsOf(draft.guiding, original?.guiding, false),
    guiding_through_imaging: draft.throughImaging,
    solving: { ...original?.solving, exposure: draft.solveExposure ?? defaultSolve },
    forecast: { ...original?.forecast, provider: draft.forecast ? "open-meteo" : null },
  };
}

// Profile ids are file names: lower-case letters, digits and dashes.
export function newProfileId(name: string, taken: Iterable<string>): string {
  const base =
    name
      .normalize("NFD")
      .replace(/[̀-ͯ]/g, "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 56) || "profile";
  const used = new Set(taken);
  let candidate = base;
  for (let n = 2; used.has(candidate); n++) candidate = `${base}-${n}`;
  return candidate;
}

// -- Trains -------------------------------------------------------------------------

export type TrainFigures = {
  // Effective focal length (with the reducer), mm.
  focal: number;
  ratio: number | null;
  // Field in degrees and scale in arcseconds per pixel, when the sensor is known.
  field: [number, number] | null;
  scale: number | null;
};

export function trainFigures(
  focal: number | null,
  aperture: number | null,
  reducer: number | null,
  sensor: SensorInfo | null | undefined,
): TrainFigures | null {
  if (focal === null || focal <= 0) return null;
  const effective = focal * (reducer ?? 1);
  const known = !!sensor && sensor.width > 0 && sensor.height > 0 && sensor.pixel_size > 0;
  const degrees = (px: number) => (((px * (sensor?.pixel_size ?? 0)) / 1000 / effective) * 180) / Math.PI;
  return {
    focal: effective,
    ratio: aperture ? effective / aperture : null,
    field: known ? [degrees(sensor.width), degrees(sensor.height)] : null,
    scale: known ? (206.265 * sensor.pixel_size) / effective : null,
  };
}

// -- Connection ---------------------------------------------------------------------

export type ConnectionSummary = {
  ready: number;
  total: number;
  // Devices that failed or were lost, in display order.
  failed: [Role, RoleState][];
  // Still coming up.
  pending: number;
};

export function connectionSummary(roles: [Role, RoleState][]): ConnectionSummary {
  const failed = roles.filter(([, device]) => device.status === "error" || device.status === "unresponsive");
  return {
    ready: roles.filter(([, device]) => device.status === "ready").length,
    total: roles.length,
    failed,
    pending: roles.filter(([, device]) => device.status === "connecting" || device.status === "waiting").length,
  };
}
