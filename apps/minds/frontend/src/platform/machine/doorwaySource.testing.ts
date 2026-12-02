// The doorway's sources read as text, for the suites that hold a list of this
// front end to the doorway's own. Deliberately NOT named *.test.ts so vitest
// does not collect it.

import { readFileSync } from "node:fs";

function doorwaySource(file: string): string {
  return readFileSync(new URL(`../../../../../../libs/doorway/src/${file}`, import.meta.url), "utf8");
}

/** The words a union of string literals in one of the doorway's sources names. */
export function wordsOfDoorwayType(file: string, typeName: string): string[] {
  const declaration = new RegExp(`export type ${typeName} =([^;]+);`).exec(doorwaySource(file));
  if (declaration === null) throw new Error(`${file} declares no ${typeName}`);
  return [...declaration[1].matchAll(/'([A-Z_]+)'/g)].map((match) => match[1]);
}

/** The value one of the doorway's sources gives a constant that is a string
 * or a number, as its text. */
export function constantOfDoorwaySource(file: string, name: string): string {
  const declaration = new RegExp(`export const ${name}(?:: [^=]+)? = ('([^']*)'|[0-9_]+);`).exec(doorwaySource(file));
  if (declaration === null) throw new Error(`${file} declares no constant ${name}`);
  return declaration[2] ?? declaration[1].replaceAll("_", "");
}

/** The strings of a constant list in one of the doorway's sources. */
export function listOfDoorwaySource(file: string, name: string): string[] {
  const declaration = new RegExp(`export const ${name} = \\[([^\\]]+)\\] as const;`).exec(doorwaySource(file));
  if (declaration === null) throw new Error(`${file} declares no list ${name}`);
  return [...declaration[1].matchAll(/'([^']+)'/g)].map((match) => match[1]);
}

/** The numbers a constant record of one of the doorway's sources gives its keys. */
export function numbersOfDoorwayRecord(file: string, name: string): Record<string, number> {
  const declaration = new RegExp(`export const ${name}[^=]*= \\{([^}]+)\\};`).exec(doorwaySource(file));
  if (declaration === null) throw new Error(`${file} declares no record ${name}`);
  return Object.fromEntries(
    [...declaration[1].matchAll(/([A-Z_]+): ([0-9]+)/g)].map((match) => [match[1], Number(match[2])]),
  );
}

/** What a function of one of the doorway's sources answers an argument, for
 * a function whose body is one template literal over its one parameter. */
export function templateFunctionOfDoorwaySource(file: string, name: string): (argument: string) => string {
  const declaration = new RegExp(
    `export function ${name}\\((\\w+): string\\): string \\{\\s*return \`([^\`]*)\`;\\s*\\}`,
  ).exec(doorwaySource(file));
  if (declaration === null) throw new Error(`${file} declares no function ${name} of one template`);
  const [, parameter, template] = declaration;
  return (argument) => template.replaceAll("${" + parameter + "}", argument);
}
