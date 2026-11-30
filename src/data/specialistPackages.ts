/* The Social Hub specialist packages.

   These five slugs are a contract between three places that previously had no shared
   definition: the cards in WorkspaceSocial, the price editor in AdminDashboard, and the
   override rows the backend stores keyed by slug (models.SpecialistPackagePrice). The
   slug is what PUT /api/admin/specialist-packages/{slug} writes, and the backend accepts
   any string - so a slug that matches no card creates an override nothing will ever
   read. Keeping the list in one place is what stops that.

   Only the price lives here. Icons are components and feature lists are copy, both of
   which belong in the page that renders them; the admin screen needs a name and the
   price it is replacing, and nothing else.

   defaultPriceLabel / defaultBasePrice are what a customer sees when no admin has set a
   price. They used to be literals inside the cards, which meant the admin screen could
   not show what it was overriding without guessing - and a guessed number presented as
   "the current price" is the kind of thing this codebase has been removing. */

export type SpecialistPackage = {
  slug: string;
  title: string;
  defaultPriceLabel: string;
  defaultBasePrice: number;
};

export const SPECIALIST_PACKAGES: SpecialistPackage[] = [
  { slug: 'social', title: 'Social Media Manager', defaultPriceLabel: 'Starting from ₹25,000/month', defaultBasePrice: 25000 },
  { slug: 'seo', title: 'SEO & GEO Specialist', defaultPriceLabel: 'Starting from ₹20,000/month', defaultBasePrice: 20000 },
  { slug: 'paid_ads', title: 'Paid Ads Specialist', defaultPriceLabel: 'Starting from ₹20,000/month', defaultBasePrice: 20000 },
  { slug: 'influencer', title: 'Influencer Campaign Manager', defaultPriceLabel: 'Starting from ₹20,000/month', defaultBasePrice: 20000 },
  { slug: 'cro', title: 'CRO Specialist', defaultPriceLabel: 'Starting from ₹20,000/project', defaultBasePrice: 20000 },
];

/* Lookup by slug. Returns undefined for an unknown slug rather than a stand-in, so a
   caller has to decide what to do about an override whose package no longer exists. */
export const packageDefaults = (slug: string): SpecialistPackage | undefined =>
  SPECIALIST_PACKAGES.find(p => p.slug === slug);
