import {z} from 'zod';

export const mediaReadinessSchema=z.object({
  state:z.enum(['unknown','paused','offline','reentry_required','partial','failed','ready']),
  reason:z.string().optional(),fixture_mode:z.boolean().default(false),external_tools:z.string().default('disabled'),
}).passthrough();
export const mediaItemSchema=z.object({
  clip_id:z.string().min(1),revision:z.number().int().positive(),state:z.enum(['Verify','Approved','missing','quarantined']),
  origin:z.enum(['user','fixture']).default('user'),relative_path:z.string().optional(),preview_asset_id:z.string().optional(),
  discovered_at:z.string().optional(),start_ms:z.number().int().nonnegative().optional(),end_ms:z.number().int().positive().optional(),
  review:z.object({watched:z.boolean(),context_checked:z.boolean(),captions_checked:z.boolean(),crop_preset:z.string(),quality:z.string(),reasons:z.array(z.string())}).nullable().optional(),
  final_validation:z.object({validated:z.boolean(),full_decode_ok:z.boolean(),sha256:z.string().optional()}).nullable().optional(),
}).passthrough();
export const mediaPageSchema=z.object({items:z.array(mediaItemSchema),total:z.number().int().nonnegative(),limit:z.number().int().positive(),offset:z.number().int().nonnegative(),readiness:mediaReadinessSchema.shape.state.optional()});
export const reviewResultSchema=z.object({clip_id:z.string(),revision:z.number().int().positive(),review_recorded:z.literal(true),organizer_status:z.string(),rights_changed:z.literal(false)}).passthrough();
export const localProfileSchema=z.object({id:z.string().uuid(),label:z.string(),revision:z.number().int().positive(),active:z.boolean(),authorization:z.record(z.string(),z.unknown()).nullable(),authorization_state:z.enum(['ready','paused','reentry_required'])});
export const importFileSchema=z.object({file_token:z.string().min(16),name:z.string(),byte_size:z.number().int().positive(),origin:z.enum(['user','fixture']).default('user')});
export const localProfilesSchema=z.object({items:z.array(localProfileSchema)});
export const importFilesSchema=z.object({items:z.array(importFileSchema),state:z.enum(['ready','paused','unknown'])});
export const mediaJobSchema=z.object({job_id:z.string(),state:z.enum(['queued','running','paused','succeeded','failed','cancelled','cancel_requested','partial']),revision:z.number().int().positive(),origin:z.enum(['user','fixture']).default('user')}).passthrough();
export const finalFilesSchema=z.object({items:z.array(importFileSchema),state:z.enum(['ready','unknown'])});
export type MediaItem=z.infer<typeof mediaItemSchema>;
export type MediaReadiness=z.infer<typeof mediaReadinessSchema>;
export type MediaReview={expected_revision:number;watched:boolean;context_checked:boolean;captions_checked:boolean;crop_preset:'preserve_source'|'center_9_16';quality:'good'|'needs_work'|'unusable'|'unknown';reasons:string[]};
