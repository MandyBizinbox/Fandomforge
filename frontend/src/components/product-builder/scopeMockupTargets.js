import { activeTemplatePrintAreas, activeTemplateScreens, resolveEffectiveProductionSetup } from "../../lib/templateProductionResolver";
import { normalisePrintAreaGeometry, printAreaDimensions } from "../../lib/printAreaGeometry";
import { asArray, getVariationColour } from "./productBuilderUtils";

const text = (value) => String(value ?? "").trim();
const normalise = (value) => text(value).toLowerCase().replace(/[^a-z0-9]+/g, "-");

const screenKeys = (screen = {}) => [
  screen.id,
  screen.view_key,
  screen.view,
  screen.screen_view,
  screen.name,
].filter(Boolean).map(normalise);

const areaKeys = (area = {}) => [
  area.id,
  area.area_key,
  area.view_key,
  area.screen_view,
  area.name,
].filter(Boolean).map(normalise);

function getArtworkSlots(group) {
  return asArray(group?.artworks).filter((slot) => {
    if (!slot) return false;
    if (slot.status === "archived" || slot.archived || slot.deleted || slot.disabled === true || slot.enabled === false) return false;
    return Boolean(slot?.original_url || slot?.text_layer || slot?.text_content)
      && Boolean(slot?.print_area_id || slot?.area_key || slot?.view_key || slot?.screen_view);
  });
}

function matchArea(areas, slot, templateAreas) {
  const exact = slot.print_area_id && areas.find((area) => text(area.id) === text(slot.print_area_id));
  if (exact) return exact;
  // An area known to the template but absent from this configuration is
  // unavailable, not an invitation to print on a different area of that view.
  if (slot.print_area_id && templateAreas.some((area) => text(area?.id) === text(slot.print_area_id))) return null;
  // A front view can contain several independent print areas. Never take
  // the first area simply because its view matches an ambiguous layer.
  for (const key of [slot.area_key, slot.print_area_id, slot.view_key, slot.screen_view].filter(Boolean)) {
    const matches = areas.filter((area) => areaKeys(area).includes(normalise(key)));
    if (matches.length === 1) return matches[0];
    if (matches.length > 1) return null;
  }
  return null;
}

function renderGeometry(area) {
  const geometry = normalisePrintAreaGeometry(area);
  return [
    area.x_pct ?? area.x ?? 0, area.y_pct ?? area.y ?? 0,
    area.width_pct ?? area.width ?? 0, area.height_pct ?? area.height ?? 0,
    area.width_mm, area.height_mm, printAreaDimensions(area), geometry.geometry_type, geometry.polygon_points,
    geometry.mask_url, geometry.rotation_deg, geometry.bleed_mm, geometry.safe_margin_mm,
  ];
}

// Resolve first. Rendering and grouping consume the same ordered list of layers.
// Slot indices identify the artwork, text, and placement inside this group.
export function buildScopeTargets(template, scopedVariations, group) {
  const slots = getArtworkSlots(group);
  const targets = new Map();
  if (!slots.length) return [];
  const members = new Set(asArray(group.variation_ids).map(String));
  for (const variation of asArray(scopedVariations)) {
    if (group.scope_type !== "all" && !members.has(String(variation?.id))) continue;
    if (!variation?.id) continue;
    const screens = activeTemplateScreens(template, variation);
    const areas = activeTemplatePrintAreas(template, variation);
    const primary = screens.find((item) => item.is_primary)
      || screens.find((item) => screenKeys(item).includes("front"))
      || screens[0];
    const views = new Map();
    slots.forEach((slot, index) => {
      const area = matchArea(areas, slot, asArray(template.print_areas));
      if (!area || area.disabled || area.enabled === false) return;
      const view = area.view_key || area.screen_view;
      const exact = area.screen_id && screens.find((item) => text(item.id) === text(area.screen_id));
      const candidates = !area.screen_id && view
        ? screens.filter((item) => screenKeys(item).includes(normalise(view)))
        : [];
      const screen = exact || (candidates.length === 1 && candidates[0]);
      if (!screen?.id) return;
      const setup = resolveEffectiveProductionSetup(template, variation, {
        screen, area, defaultPrintArea: area,
      });
      const effective = setup.printAreaOverride || area;
      if (effective.disabled || effective.enabled === false || effective.archived || effective.status === "archived") return;
      // Legacy variation.image_url is a single primary blank. Prefer it to
      // a template placeholder, but never project it onto the other faces.
      const useLegacyPrimary = primary?.id === screen.id
        && setup.sourceMap?.image === "exact variation"
        && setup.sourceMap?.viewImage === "template";
      const baseUrl = (useLegacyPrimary && setup.imageUrl)
        || setup.viewImageUrl || (primary?.id === screen.id ? setup.imageUrl : "");
      if (!views.has(screen.id)) views.set(screen.id, { screen, baseUrl, layers: [] });
      const target = views.get(screen.id);
      if (!baseUrl) {
        target.error = "No blank image is available for a selected artwork view.";
      } else if (baseUrl !== target.baseUrl) {
        target.error = "Artwork layers on the same view resolved to conflicting blank images.";
      }
      target.layers.push({ index, slot, area: effective });
    });

    for (const view of views.values()) {
      const { screen, baseUrl, layers } = view;
      const key = JSON.stringify([
        getVariationColour(variation), screen.id, screen.view_key, baseUrl, view.error,
        layers.map(({ index, area }) => [index, renderGeometry(area)]),
      ]);
      if (!targets.has(key)) targets.set(key, { ...view, variation, variationIds: [] });
      const ids = targets.get(key).variationIds;
      if (!ids.includes(variation.id)) ids.push(variation.id);
    }
  }
  return Array.from(targets.values());
}

export function replaceGeneratedMockups(group, rows) {
  const previous = [...asArray(group.variation_mockups), ...asArray(group.derived_mockup_images)].filter(Boolean);
  const manual = (row) => row && row.source !== "scope_generated";
  const keepPrimary = group.primary_mockup_image_url && !previous.some(
    (row) => !manual(row) && row.image_url === group.primary_mockup_image_url
  );
  if (!rows.length && previous.every(manual)) return group;
  return {
    ...group,
    variation_mockups: [...asArray(group.variation_mockups).filter(manual), ...rows],
    derived_mockup_images: [...asArray(group.derived_mockup_images).filter(manual), ...rows],
    primary_mockup_image_url: keepPrimary
      ? group.primary_mockup_image_url
      : rows[0]?.image_url || previous.find((row) => manual(row) && row?.image_url)?.image_url || "",
  };
}

export function getColourLabel(variation = {}) {
  return text(getVariationColour(variation) || "Default");
}

export function generatedScopeRow(group, target, imageUrl) {
  const { screen, variation, variationIds } = target;
  const viewKey = screen.view_key || screen.screen_view || screen.name || screen.id;
  return {
    id: `scope-mockup-${group.id}-${variation.id}-${screen.id || normalise(viewKey)}`,
    variation_id: variation.id,
    variation_ids: [...variationIds],
    variation_label: `${group.label || "Artwork scope"} — ${getColourLabel(variation)}`,
    variation_colour: getColourLabel(variation),
    scope_type: group.scope_type || "custom",
    scope_label: group.label || "Artwork scope",
    attribute_key: group.attribute_key || "",
    attribute_value: group.attribute_value || "",
    screen_id: screen.id || "",
    view_key: viewKey,
    role: "artwork_scope_mockup",
    image_url: imageUrl,
    status: "approved",
    source: "scope_generated",
    generated_at: new Date().toISOString(),
    artwork_group_id: group.id,
  };
}

export function assignScopeMockups(baseVariations, groups) {
  const mockupMap = new Map();
  asArray(groups)
    .flatMap((group) => asArray(group.variation_mockups))
    .filter((mockup) => mockup?.image_url)
    .forEach((mockup) => {
      const ids = asArray(mockup.variation_ids).length ? asArray(mockup.variation_ids) : [mockup.variation_id];
      ids.filter(Boolean).forEach((id) => mockupMap.set(id, [...(mockupMap.get(id) || []), mockup]));
    });
  return baseVariations.map((variation) => {
    const mockups = mockupMap.get(variation.template_variation_id || variation.id) || [];
    return {
      ...variation,
      variation_mockups: mockups,
      mockup_images: mockups.map((item) => item.image_url).filter(Boolean),
      mockup_image_url: mockups[0]?.image_url || "",
      primary_mockup_image_url: mockups[0]?.image_url || "",
    };
  });
}
