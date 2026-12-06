import { describe, expect, it } from "vitest";

import {
  nearestImbueCloudRegion,
  US_EAST_REGION,
  US_WEST_REGION,
} from "./nearestRegion";

describe("the region suggested for a new workspace", () => {
  it.each([
    // North America from the Mountain zone westward.
    "America/Los_Angeles",
    "America/Vancouver",
    "America/Denver",
    "America/Edmonton",
    // Arizona keeps Mountain time all year.
    "America/Phoenix",
    "America/Anchorage",
    "Pacific/Honolulu",
    // Asia from Afghanistan eastward, and the Pacific.
    "Asia/Kabul",
    "Asia/Kolkata",
    "Asia/Singapore",
    "Asia/Tokyo",
    "Australia/Sydney",
    "Pacific/Auckland",
    "Pacific/Kiritimati",
  ])("is the west for a browser in %s", (timezone) => {
    expect(nearestImbueCloudRegion(timezone)).toBe(US_WEST_REGION);
  });

  it.each([
    // Central time is one hour east of the line, in summer as in winter.
    "America/Chicago",
    "America/Regina",
    "America/Mexico_City",
    "America/New_York",
    "America/Toronto",
    "America/Sao_Paulo",
    "Atlantic/Reykjavik",
    "Europe/London",
    "Europe/Berlin",
    "Africa/Johannesburg",
    "Europe/Moscow",
    // West Asia, up to the last zone before Afghanistan.
    "Asia/Tehran",
    "Asia/Dubai",
  ])("is the east for a browser in %s", (timezone) => {
    expect(nearestImbueCloudRegion(timezone)).toBe(US_EAST_REGION);
  });

  it.each([null, "UTC", "Etc/UTC", "Not/A_Zone", ""])(
    "is the east for a browser whose zone (%j) places it nowhere",
    (timezone) => {
      expect(nearestImbueCloudRegion(timezone)).toBe(US_EAST_REGION);
    },
  );
});
