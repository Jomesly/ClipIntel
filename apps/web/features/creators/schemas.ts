import {fromJSONSchema} from 'zod';
import contract from '../../../../packages/shared-types/management.schema.json';
// Generated from Python; custom URL, evidence and relationship checks remain authoritative on the API.
export type Kind = 'creators'|'groups'|'platforms'|'sources';
export type Property = {type?:string;title?:string;default?:unknown;enum?:string[];maxLength?:number;minimum?:number;maximum?:number;anyOf?:Property[];items?:Property};
export const inputs=contract.inputs as unknown as Record<string,{properties:Record<string,Property>;required?:string[]}>;
const schemas=Object.fromEntries(Object.entries(contract.inputs).map(([kind,schema])=>[kind,fromJSONSchema(schema as Parameters<typeof fromJSONSchema>[0])]));
export function parseInput(kind:string,input:unknown):Record<string,unknown> {
  const schema=schemas[kind];
  if(!schema) throw new Error('Unknown input kind');
  const result=schema.parse(input) as Record<string,unknown>;
  for(const [key,definition] of Object.entries(inputs[kind].properties)) {
    if(result[key]===undefined && definition.type==='array')result[key]=[];
  }
  return result;
}
