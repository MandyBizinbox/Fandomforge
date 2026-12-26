import { assignScopeMockups, buildScopeTargets, generatedScopeRow, replaceGeneratedMockups } from "./scopeMockupTargets";
import {
  PRODUCTION_CONFIG_KEY,
  compileVariableTemplateProduction,
  setVariationProductionConfiguration,
} from "../../lib/variationProductionConfig";
import { getProductGalleryImages } from "../product/productDisplayUtils";

jest.mock("../../lib/api", () => ({ assetUrl: (url) => url, http: {} }));

const screen = { id: "front", view_key: "front", name: "Front", image_url: "/default.png" };
const area = {
  id: "chest", screen_id: "front", view_key: "front", area_key: "chest",
  x_pct: 5, y_pct: 10, width_pct: 80, height_pct: 70, width_mm: 280, height_mm: 320,
};
const template = { mockup_screens: [screen], print_areas: [area] };
const artwork = { print_area_id: "chest", original_url: "/art.png" };
const all = { id: "g", scope_type: "all", artworks: [artwork] };
const rows = ["black-M", "black-XL", "white-M"].map((id) => {
  const [Colour, Size] = id.split("-");
  return { id, attributes: { Colour, Size }, mockup_screen_overrides: { front: `/${id}.png` } };
});
const black = rows.slice(0, 2);
function custom(members) {
  return { ...all, scope_type: "custom", variation_ids: members.map((v) => v.id) };
}

describe("Step 10: target counts AND variation assignments", () => {
  test.each([
    ["default", all, rows],
    ["explicit across colours", custom(rows), rows],
    ["one colour with its own blanks", custom(black), black],
  ])("%s", (_name, scope, members) => {
    const targets = buildScopeTargets(template, rows, scope);
    const generated = targets.map((target) => generatedScopeRow(scope, target, target.baseUrl));
    const next = replaceGeneratedMockups(scope, generated);
    const submitted = assignScopeMockups(rows.map(({ id }) => ({ id: "shop-" + id, template_variation_id: id })), [next]);
    for (const v of submitted) {
      const expected = members.filter((member) => member.id === v.template_variation_id);
      expect(v.mockup_images).toEqual(expected.map((member) => member.mockup_screen_overrides.front));
    }
    expect(targets).toHaveLength(members.length);
    for (const item of members) {
      const assigned = targets.filter((target) => target.variationIds.includes(item.id));
      expect(assigned.map((target) => target.baseUrl)).toEqual([item.mockup_screen_overrides.front]);
      expect(assigned[0].variationIds).toEqual([item.id]);
    }
  });

  test.each([all, custom(black)])("one equivalent blank serves both sizes: %p", (scope) => {
    const same = black.map((v) => ({ ...v, mockup_screen_overrides: { front: "/shared.png" } }));
    const targets = buildScopeTargets(template, same, scope);
    expect(targets).toHaveLength(1);
    const row = generatedScopeRow(scope, targets[0], "/shared-result.png");
    const submitted = assignScopeMockups(rows, [replaceGeneratedMockups(scope, [row])]);
    expect(submitted.map((v) => v.mockup_images)).toEqual([["/shared-result.png"], ["/shared-result.png"], []]);
    expect(targets[0].variationIds).toEqual(["black-M", "black-XL"]);
    expect(targets[0].baseUrl).toBe("/shared.png");
  });

  test("no accidental assignment outside a custom scope, even with a shared blank", () => {
    const same = black.map((v) => ({ ...v, mockup_screen_overrides: { front: "/same.png" } }));
    const targets = buildScopeTargets(template, same, custom([same[1]]));
    expect(targets.map((target) => target.variationIds)).toEqual([["black-XL"]]);
    expect(buildScopeTargets(template, same, custom([]))).toEqual([]);
  });

  test("same blank but different second print area splits the view and changes rendering", () => {
    const pocket = { ...area, id: "pocket", area_key: "pocket", x_pct: 65, width_pct: 20 };
    const group = { ...all, artworks: [artwork, { print_area_id: "pocket", text_content: "FF" }] };
    const variations = black.map((v, index) => ({
      ...v, mockup_screen_overrides: {},
      print_area_overrides: index ? { pocket: { x_pct: 72, width_mm: 70 } } : {},
    }));
    const targets = buildScopeTargets({ ...template, print_areas: [area, pocket] }, variations, group);
    expect(targets).toHaveLength(2);
    expect(targets[1].layers.map((layer) => layer.area.x_pct)).toEqual([5, 72]);
    expect(targets[1].layers[1].area.width_mm).toBe(70);
    expect(targets[0].layers[1].area.x_pct).toBe(65);
  });

  test("active views are independent; inactive artwork cannot create a back mockup", () => {
    const both = {
      mockup_screens: [screen, { id: "back", view_key: "back", image_url: "/back.png" }],
      print_areas: [area, { ...area, id: "rear", screen_id: "back", view_key: "back", area_key: "rear" }],
    };
    const back = { print_area_id: "rear", original_url: "/rear.png" };
    const plan = (slot) => buildScopeTargets(both, black, { ...all, artworks: [artwork, slot] });
    expect(plan({ ...back, archived: true })).toHaveLength(2);
    const views = plan(back);
    expect(views).toHaveLength(3);
    expect(views.find((row) => row.screen.id === "back").variationIds).toEqual(["black-M", "black-XL"]);
  });

  test("legacy variation cover only replaces the primary placeholder, never a per-view override", () => {
    const both = {
      mockup_screens: [screen, { id: "back", view_key: "back", image_url: "/back.png" }],
      print_areas: [area, { ...area, id: "rear", screen_id: "back", view_key: "back", area_key: "rear" }],
    };
    const group = { ...all, artworks: [artwork, { print_area_id: "rear", original_url: "/rear-art.png" }] };
    const selections = black.map((v, i) => ({
      ...v, image_url: "/cover-" + i + ".png",
      mockup_screen_overrides: i ? { front: "/specific.png" } : {},
    }));
    const targets = buildScopeTargets(both, selections, group);
    expect(targets.map((target) => target.baseUrl).sort()).toEqual(["/back.png", "/cover-0.png", "/specific.png"]);
    expect(targets.find((target) => target.screen.id === "back").variationIds).toEqual(black.map((v) => v.id));
  });

  test("a removed area must not transfer artwork to another area on the same view", () => {
    const inactive = { ...area, id: "old", status: "archived" };
    const group = { ...all, artworks: [{ ...artwork, print_area_id: "old", view_key: "front" }] };
    expect(buildScopeTargets({ ...template, print_areas: [inactive, area] }, rows, group)).toEqual([]);
  });

  test("Studio V3: replace just XL front, compile, reload and resolve both faces", () => {
    const stored = black.map((variation) => setVariationProductionConfiguration(variation, {
      screens: [
        { ...screen, image_url: "/same.png" },
        { id: "back", view_key: "back", view: "back", name: "Back", image_url: "/rear.png" },
      ],
      print_areas: [area, { ...area, id: "rear", area_key: "rear", screen_id: "back", view_key: "back", screen_view: "back" }],
    }));
    const original = compileVariableTemplateProduction({ ...template, variations: stored }, stored);
    const edited = original.variations.map((variation, i) => {
      if (!i) return variation;
      const config = variation.print_area_overrides[PRODUCTION_CONFIG_KEY];
      return setVariationProductionConfiguration(variation, {
        ...config,
        screens: config.screens.map((row) => row.view_key === "front" ? { ...row, image_url: "/xl.png" } : row),
      });
    });
    const saved = JSON.parse(JSON.stringify(compileVariableTemplateProduction({ ...original, variations: edited }, edited)));
    const group = { ...all, artworks: saved.print_areas.map((a) => ({ ...artwork, print_area_id: a.id })) };
    const targets = buildScopeTargets(saved, saved.variations, group);
    expect(targets).toHaveLength(3);
    for (const v of saved.variations) {
      const urls = targets.filter((target) => target.variationIds.includes(v.id)).map((target) => target.baseUrl);
      expect(urls.sort()).toEqual([v.id === "black-XL" ? "/xl.png" : "/same.png", "/rear.png"].sort());
    }
  });

  test("regeneration replaces obsolete representatives, not manual uploads", () => {
    const manual = { source: "manual", image_url: "/manual.png" };
    const old = { source: "scope_generated", variation_id: "old", image_url: "/old.png" };
    const group = { ...all, variation_mockups: [old, manual], derived_mockup_images: [old], primary_mockup_image_url: old.image_url };
    const row = { ...old, variation_id: "new", image_url: "/new.png" };
    const next = replaceGeneratedMockups(group, [row]);
    expect(next.variation_mockups).toEqual([manual, row]);
    expect(next.derived_mockup_images).toEqual([row]);
    expect(next.primary_mockup_image_url).toBe(row.image_url);
    expect(replaceGeneratedMockups(next, [])).toMatchObject({
      variation_mockups: [manual], derived_mockup_images: [], primary_mockup_image_url: manual.image_url,
    });
    expect(replaceGeneratedMockups({ ...group, primary_mockup_image_url: manual.image_url }, [row]).primary_mockup_image_url).toBe(manual.image_url);
  });
});

describe("Storefront gallery selection", () => {
  const variations = rows.map(({ id }) => ({
    id: "shop-" + id, template_variation_id: id,
    primary_mockup_image_url: "/" + id + ".png", mockup_images: ["/" + id + ".png"],
  }));
  const product = { variations, primary_mockup_image_url: "/black-M.png", mockup_images: ["/black-M.png", "/white-M.png", "/info.png"] };
  test.each(variations)("a variation without groups still has its own primary: $id", (v) => {
    expect(getProductGalleryImages({ variations }, v)).toEqual([v.primary_mockup_image_url]);
  });
  test("only the selected blank plus shared material", () => {
    expect(getProductGalleryImages(product, variations[2])).toEqual(["/white-M.png", "/info.png"]);
    expect(getProductGalleryImages(product, variations[1])).toEqual(["/black-XL.png", "/info.png"]);
    expect(getProductGalleryImages(product)).toEqual(product.mockup_images);
  });
  test("legacy group primary beats a generic product cover, not another SKU's gallery", () => {
    const groups = variations.map((v) => ({
      scope_type: "variation", variation_ids: [v.template_variation_id],
      primary_mockup_image_url: v.primary_mockup_image_url,
    }));
    const grouped = { ...product, artwork_groups: groups };
    expect(getProductGalleryImages(grouped, { id: "white-M" })).toEqual(["/white-M.png", "/info.png"]);
    expect(getProductGalleryImages(grouped, { id: "other" })).toEqual(["/info.png"]);
    expect(getProductGalleryImages({ mockup_url: "/legacy.png" }, { id: "other" })).toEqual(["/legacy.png"]);
  });
  test("use the scoped row, not the all-group primary or first sibling", () => {
    const group = { ...all, primary_mockup_image_url: "/black-M.png", variation_mockups: [
      { variation_ids: ["black-M"], image_url: "/black-M.png" },
      { variation_ids: ["black-XL", "white-M"], image_url: "/shared.png" },
    ] };
    expect(getProductGalleryImages({ artwork_groups: [group] }, { id: "white-M" })).toEqual(["/shared.png"]);
  });
});
