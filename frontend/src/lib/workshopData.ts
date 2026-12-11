import { listWorkshops } from '$lib/api';
import { createWorkshopFetcher } from '$lib/workshopFetch';

/** Shared by `routes/workshops/+page.ts` (fetches) and the page (refreshes). */
export const workshopFetcher = createWorkshopFetcher((params) => listWorkshops(params));

/** `depends()` key for the workshop list: `invalidate()` it to refetch. */
export const WORKSHOPS_DEPENDENCY = 'app:workshops';
