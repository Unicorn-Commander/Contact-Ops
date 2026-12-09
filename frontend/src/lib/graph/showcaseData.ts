import type { EgoGraph, GraphLink, GraphNode } from "@/hooks/useEgoGraph";
import { clusterPalette, colorForCluster, showcaseEdgeColors } from "@/lib/graph/colorScheme";

export const SHOWCASE_RELATIONSHIP_TYPES = [
  "WORKS_AT",
  "KNOWS",
  "INTRODUCED_BY",
  "MEETING_WITH",
  "EMAILED",
  "CUSTOMER_OF",
  "INTERESTED_IN"
] as const;

export const SHOWCASE_CLUSTERS = [
  "signal guild",
  "field studio",
  "civic commons",
  "quiet systems",
  "lumen commons"
] as const;

const firstNames = [
  "Mira", "Kian", "Nella", "Soren", "Veda", "Ivo", "Luma", "Tavi", "Niko", "Elara",
  "Riven", "Sela", "Oren", "Yara", "Cato", "Vian", "Fia", "Jalen", "Nomi", "Zuri",
  "Kael", "Mera", "Olya", "Ren"
] as const;

const lastNames = ["Vey", "Quill", "Daro", "Solan", "Mire", "Kest", "Vale", "Nor", "Elsen", "Voss"] as const;

export const SHOWCASE_ORGANIZATIONS = [
  "Asterquill Labs",
  "Morrowline Studio",
  "Nimbleglass Systems",
  "Quenby Signal",
  "Cinderpeak Works",
  "Luma Forge",
  "Vesperline",
  "Oxbow Atlas",
  "Threadwell",
  "Brindle Circuit",
  "Velora House",
  "Pineward Labs",
  "Fablemesh",
  "Sable Meridian",
  "Hushpoint",
  "Orbitloom",
  "Mosaic Vale",
  "Cinderbyte",
  "Juniper Relay",
  "Kiteglass",
  "Lantern Fold",
  "Northwink",
  "Rook & Raster",
  "Softsignal",
  "Tallow & Thread"
] as const;

export const SHOWCASE_TOPICS = [
  "Signal design",
  "Graph literacy",
  "Trust systems",
  "Remote rituals",
  "Civic data",
  "Climate interfaces",
  "Open protocols",
  "Field research",
  "Narrative ops",
  "Human-AI teams"
] as const;

export type ShowcaseNode = GraphNode & {
  cluster: string;
  degree: number;
  subtitle: string;
  description: string;
};

export type ShowcaseGraph = Omit<EgoGraph, "nodes"> & {
  nodes: ShowcaseNode[];
};

function makeNode(
  id: string,
  name: string,
  kind: string,
  group: string,
  cluster: string,
  subtitle: string,
  description: string
): ShowcaseNode {
  return {
    id,
    name,
    kind,
    group,
    cluster,
    degree: 0,
    val: 4,
    color: colorForCluster(cluster),
    subtitle,
    description
  };
}

function addLink(links: GraphLink[], source: string, target: string, type: string, strength: number) {
  links.push({
    source,
    target,
    type,
    strength,
    color: showcaseEdgeColors[type] ?? clusterPalette[0]
  });
}

/**
 * Build the complete offline filming graph. No random source is used: the same
 * seed and catalogs always produce the same nodes, ordering, and relationships.
 */
export function createShowcaseGraph(seed = 17): ShowcaseGraph {
  const nodes: ShowcaseNode[] = [];
  const links: GraphLink[] = [];
  const personIds: string[] = [];
  const organizationIds: string[] = [];
  const topicIds: string[] = [];

  for (let index = 0; index < 120; index += 1) {
    const first = firstNames[(index * 7 + seed) % firstNames.length];
    const last = lastNames[(index * 3 + seed) % lastNames.length];
    const orgIndex = (index * 11 + seed) % SHOWCASE_ORGANIZATIONS.length;
    const cluster = SHOWCASE_CLUSTERS[orgIndex % SHOWCASE_CLUSTERS.length];
    const id = `showcase-person-${String(index + 1).padStart(3, "0")}`;
    personIds.push(id);
    nodes.push(
      makeNode(
        id,
        `${first} ${last}`,
        "Person",
        SHOWCASE_ORGANIZATIONS[orgIndex],
        cluster,
        `${["Connector", "Research lead", "Product architect", "Signal editor", "Community lead"][index % 5]} · ${SHOWCASE_ORGANIZATIONS[orgIndex]}`,
        `A fictional contact in the ${cluster} community whose network is modeled entirely for the Contact-Ops product film.`
      )
    );
  }

  for (let index = 0; index < SHOWCASE_ORGANIZATIONS.length; index += 1) {
    const id = `showcase-org-${String(index + 1).padStart(2, "0")}`;
    const cluster = SHOWCASE_CLUSTERS[index % SHOWCASE_CLUSTERS.length];
    organizationIds.push(id);
    nodes.push(
      makeNode(
        id,
        SHOWCASE_ORGANIZATIONS[index],
        "Organization",
        cluster,
        cluster,
        `Organization · ${cluster}`,
        `A fictional organization in the ${cluster} cluster. Its edges are synthetic and included only to make the showcase network feel lived in.`
      )
    );
  }

  for (let index = 0; index < SHOWCASE_TOPICS.length; index += 1) {
    const id = `showcase-topic-${String(index + 1).padStart(2, "0")}`;
    const cluster = SHOWCASE_CLUSTERS[index % SHOWCASE_CLUSTERS.length];
    topicIds.push(id);
    nodes.push(
      makeNode(
        id,
        SHOWCASE_TOPICS[index],
        "Topic",
        cluster,
        cluster,
        `Topic · ${cluster}`,
        `A fictional conversation theme shared by several contacts in the ${cluster} community.`
      )
    );
  }

  // Employment spine: every fictional person belongs to one fictional org.
  for (let index = 0; index < personIds.length; index += 1) {
    const orgIndex = (index * 11 + seed) % SHOWCASE_ORGANIZATIONS.length;
    addLink(links, personIds[index], organizationIds[orgIndex], "WORKS_AT", 0.95 - (index % 4) * 0.03);
  }

  // Local community ties make the five clusters visually legible. The person
  // catalogue is assigned by `(index + seed) % 5`, so local person hops use
  // multiples of five; a small deterministic subset deliberately crosses that
  // boundary to create the handful of bridge stories the film needs.
  for (let index = 0; index < personIds.length; index += 1) {
    const person = personIds[index];
    const knowsPeer = index % 19 === 0 ? index + 1 : index + 5;
    const knowsSecondPeer = index % 23 === 0 ? index + 2 : index + 10;
    addLink(links, person, personIds[knowsPeer % personIds.length], "KNOWS", 0.76 + (index % 4) * 0.04);
    addLink(links, person, personIds[knowsSecondPeer % personIds.length], "KNOWS", 0.68 + (index % 5) * 0.04);
    if (index % 2 === 0) {
      const introducedPeer = index % 29 === 0 ? index + 1 : index + 15;
      addLink(links, person, personIds[introducedPeer % personIds.length], "INTRODUCED_BY", 0.61 + (index % 3) * 0.06);
    }
    if (index % 2 === 1) {
      const meetingPeer = index % 31 === 1 ? index + 1 : index + 20;
      addLink(links, person, personIds[meetingPeer % personIds.length], "MEETING_WITH", 0.72 + (index % 3) * 0.05);
    }
    const emailedPeer = index % 13 === 0 ? index + 1 : index + 25;
    addLink(links, person, personIds[emailedPeer % personIds.length], "EMAILED", 0.55 + (index % 6) * 0.05);
    addLink(links, person, topicIds[(index + seed) % topicIds.length], "INTERESTED_IN", 0.64 + (index % 4) * 0.05);
    if (index % 3 === 0) {
      const topicIndex = index % 17 === 0 ? index + 1 + seed : index + 5 + seed;
      addLink(links, person, topicIds[topicIndex % topicIds.length], "INTERESTED_IN", 0.58 + (index % 5) * 0.04);
    }
  }

  // A small directed org-to-org customer chain adds a second order of meaning
  // for the CUSTOMER_OF filter without pretending people own companies.
  for (let index = 0; index < organizationIds.length; index += 1) {
    const customerIndex = index % 5 === 0 ? index + 7 : index + 5;
    addLink(links, organizationIds[index], organizationIds[customerIndex % organizationIds.length], "CUSTOMER_OF", 0.58 + (index % 5) * 0.05);
  }

  const degree = new Map<string, number>();
  for (const link of links) {
    degree.set(link.source, (degree.get(link.source) ?? 0) + 1);
    degree.set(link.target, (degree.get(link.target) ?? 0) + 1);
  }
  const finalizedNodes = nodes.map((node) => ({
    ...node,
    degree: degree.get(node.id) ?? 0,
    val: Math.max(4, degree.get(node.id) ?? 0)
  }));

  return {
    nodes: finalizedNodes,
    links,
    node_count: finalizedNodes.length,
    edge_count: links.length,
    truncated: false
  };
}

export function nodeKindLabel(kind: string) {
  if (kind === "Organization") return "organisations";
  if (kind === "Topic") return "topics";
  return "people";
}
