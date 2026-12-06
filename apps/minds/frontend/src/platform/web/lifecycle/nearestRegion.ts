// The region the create form suggests for a new workspace. On the desktop the
// backend picks it from where this computer's address places it
// (imbue/minds/desktop_client/region_preference.py); the web has no backend,
// and a page may ask no other site where it is, so the browser's timezone
// stands in for the place.

export const US_EAST_REGION = "US-EAST-VA";
export const US_WEST_REGION = "US-WEST-OR";

/** The regions a machine can be asked for, the one suggested to a browser
 * that names no zone first. No operation of the connector lists them, so
 * they are the labels its machines carry, as the desktop's backend holds
 * them too. */
export const IMBUE_CLOUD_REGIONS: readonly string[] = [
  US_EAST_REGION,
  US_WEST_REGION,
];

/** The zones nearer the east, by how far their winter clocks are from UTC:
 * from North America's Central zone to the Gulf. West of the first is the
 * Mountain zone, and east of the second Afghanistan, Asia and the Pacific. */
const EAST_REGION_MIN_UTC_OFFSET_HOURS = -6;
const EAST_REGION_MAX_UTC_OFFSET_HOURS = 4;

const MINUTES_PER_HOUR = 60;

/** How far a zone's clocks are from UTC in the northern winter, in hours,
 * or null for a name the browser knows no zone by. Winter, because a summer
 * hour would put Denver in the Central zone's place. */
function winterUtcOffsetHoursOf(timezone: string): number | null {
  const winter = new Date(Date.UTC(new Date().getUTCFullYear(), 0, 1));
  let zoneName: string | undefined;
  try {
    zoneName = new Intl.DateTimeFormat("en-US", {
      timeZone: timezone,
      timeZoneName: "longOffset",
    })
      .formatToParts(winter)
      .find((part) => part.type === "timeZoneName")?.value;
  } catch (error) {
    // A name that is no zone is a RangeError, and anything else is not expected.
    if (error instanceof RangeError) return null;
    throw error;
  }
  // "GMT", "GMT-07:00" or "GMT+05:30".
  const offset = /^GMT(?:([+-])(\d{2}):(\d{2}))?$/.exec(zoneName ?? "");
  if (offset === null) return null;
  if (offset[1] === undefined) return 0;
  const hours = Number(offset[2]) + Number(offset[3]) / MINUTES_PER_HOUR;
  return offset[1] === "-" ? -hours : hours;
}

/** The region nearest to a browser in the zone given: the west for North
 * America from the Mountain zone westward and for Asia and the Pacific, and
 * the east for everywhere else, and for a browser that names no zone. */
export function nearestImbueCloudRegion(timezone: string | null): string {
  const offsetHours =
    timezone === null ? null : winterUtcOffsetHoursOf(timezone);
  if (offsetHours === null) return US_EAST_REGION;
  return offsetHours >= EAST_REGION_MIN_UTC_OFFSET_HOURS &&
    offsetHours <= EAST_REGION_MAX_UTC_OFFSET_HOURS
    ? US_EAST_REGION
    : US_WEST_REGION;
}
