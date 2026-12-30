import type { CollectionEntry } from 'astro:content';
import 'vfile';

// The link validator also reads frontmatter through rehype's VFile. At that
// stage the collection defaults have not been applied and slug is still a field.
type Frontmatter = Partial<CollectionEntry<'docs'>['data']> & { slug?: string };

declare module 'vfile' {
	interface DataMap {
		astro: { frontmatter?: Frontmatter };
	}
}
