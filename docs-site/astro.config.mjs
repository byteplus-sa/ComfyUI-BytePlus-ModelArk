// @ts-check
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import starlightLinksValidator from 'starlight-links-validator';
import { readFileSync } from 'node:fs';

/** @type {import('./src/components/lib').Node[]} */
const nodes = JSON.parse(readFileSync(new URL('./src/data/nodes.json', import.meta.url), 'utf-8'));
/** @type {import('./src/components/lib').Template[]} */
const templates = JSON.parse(readFileSync(new URL('./src/data/templates.json', import.meta.url), 'utf-8'));

/**
 * Group sidebar entries in their original order.
 * @template {{ group: string, slug: string }} Entry
 * @param {Entry[]} items
 * @param {'nodes' | 'templates'} folder
 * @param {(item: Entry) => string} label
 */
function grouped(items, folder, label) {
	/** @type {{ label: string, collapsed: boolean, items: { label: string, slug: string }[] }[]} */
	const groups = [];
	for (const item of items) {
		let group = groups.find((g) => g.label === item.group);
		if (!group) {
			group = { label: item.group, collapsed: false, items: [] };
			groups.push(group);
		}
		group.items.push({ label: label(item), slug: `${folder}/${item.slug}` });
	}
	return groups;
}

// https://astro.build/config
export default defineConfig({
	// GitHub Pages project site. Change both when a custom domain is added.
	site: 'https://byteplus-sa.github.io',
	base: '/ComfyUI-BytePlus-ModelArk',
	integrations: [
		starlight({
			title: 'BytePlus ModelArk for ComfyUI',
			logo: {
				light: './src/assets/byteplus-mark-light.svg',
				dark: './src/assets/byteplus-mark-dark.svg',
				alt: 'BytePlus',
			},
			head: [
				// Tap or click a screenshot to view it full size (pan and zoom on phones).
				{ tag: 'script', attrs: { src: '/ComfyUI-BytePlus-ModelArk/lightbox.js', defer: true } },
				// External links (GitHub, consoles) open in a new tab.
				{
					tag: 'script',
					content:
						"document.addEventListener('DOMContentLoaded',function(){for(const a of document.querySelectorAll('a[href^=\"http\"]')){try{if(new URL(a.href).host!==location.host){a.target='_blank';a.rel='noopener noreferrer';}}catch(e){}}});",
				},
			],
			description:
				'Seedream, Seedance, Seed Audio 1.5, Seed, DeepSeek and GLM language models, Seed Speech, OmniHuman avatars and AI MediaKit nodes for ComfyUI, using your own BytePlus API keys.',
			social: [
				{ icon: 'github', label: 'GitHub', href: 'https://github.com/byteplus-sa/ComfyUI-BytePlus-ModelArk' },
			],
			editLink: {
				baseUrl: 'https://github.com/byteplus-sa/ComfyUI-BytePlus-ModelArk/edit/main/docs-site/',
			},
			plugins: [starlightLinksValidator({ errorOnRelativeLinks: false })],
			customCss: ['./src/styles/custom.css'],
			expressiveCode: {
				themes: ['vitesse-black', 'vitesse-light'],
				styleOverrides: { borderRadius: '8px', borderColor: 'var(--sl-color-hairline)', codeBackground: 'var(--sl-color-gray-6)' },
			},
			sidebar: [
				{
					label: 'Get started',
					items: [
						{ slug: 'get-started/install' },
						{ slug: 'get-started/api-keys' },
						{ slug: 'get-started/first-run' },
						{ slug: 'get-started/update' },
					],
				},
				{
					label: 'Custom Apps',
					items: [
						{ slug: 'custom-apps', label: 'Overview' },
						{ slug: 'custom-apps/avatar-studio', label: 'Avatar Studio' },
					],
				},
				{
					label: 'Tutorials',
					items: [
						{ slug: 'tutorials', label: 'Course overview' },
						{ slug: 'tutorials/install-comfyui', label: '1. Install ComfyUI' },
						{ slug: 'tutorials/set-up-api-key', label: '2. Set up your API key' },
						{ slug: 'tutorials/build-your-first-workflow', label: '3. Understand and build a workflow' },
						{ slug: 'tutorials/refine-product-images', label: '4. Create and refine product images' },
						{ slug: 'tutorials/image-to-video', label: '5. Turn an image into video' },
						{ slug: 'tutorials/final-project', label: '6. Final project' },
					],
				},
				{
					label: 'Concepts',
					items: [
						{ slug: 'concepts/keys-and-regions' },
						{ slug: 'concepts/billing-and-cost' },
						{ slug: 'concepts/reference-media' },
						{ slug: 'concepts/draft-mode' },
						{ slug: 'concepts/interrupts' },
					],
				},
				{
					label: 'Nodes',
					collapsed: true,
					items: [{ slug: 'nodes', label: 'Overview' }, ...grouped(nodes, 'nodes', (n) => (n.display_name.replace(/^BytePlus /, '').length < 5 ? n.display_name : n.display_name.replace(/^BytePlus /, '')))],
				},
				{
					label: 'Templates',
					collapsed: true,
					items: [{ slug: 'templates', label: 'Overview' }, ...grouped(templates, 'templates', (t) => t.title)],
				},
				{ label: 'Models', slug: 'models' },
				{ label: 'Troubleshooting', slug: 'troubleshooting' },
				{ label: 'Contributing', slug: 'contributing' },
			],
		}),
	],
});
