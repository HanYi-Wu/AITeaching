import type { Edge } from "@xyflow/react";

/** A→B and B→A have to share a single set of lanes. */
export function separateRelations(edges: Edge[], mindMap = false): Edge[] {
  const pairs = new Map<string, { count: number; index: number }>();
  const groups = edges.map(({ source, target }) => {
    const key = JSON.stringify(source < target ? [source, target] : [target, source]);
    const group = pairs.get(key) ?? { count: 0, index: 0 };
    pairs.set(key, group);
    group.count++;
    return group;
  });
  return edges.map((edge, i) => {
    const group = groups[i];
    if (group.count === 1 && edge.source !== edge.target) return edge;
    const lane = group.index++ - (group.count - 1) / 2;
    return {
      ...edge,
      type: "circleChord",
      data: { ...edge.data, mindMap, lane: edge.source <= edge.target ? lane : -lane },
    };
  });
}

export function relationCurve(x1: number, y1: number, x2: number, y2: number, lane: number) {
  const distance = Math.hypot(x2 - x1, y2 - y1) || 1;
  const nx = (y1 - y2) / distance, ny = (x2 - x1) / distance;
  const shift = lane * (34 + Math.abs(nx) * 30);
  const x = (x1 + x2) / 2, y = (y1 + y2) / 2;
  return {
    path: `M ${x1},${y1} Q ${x + nx * shift * 2},${y + ny * shift * 2} ${x2},${y2}`,
    labelX: x + nx * shift,
    labelY: y + ny * shift,
  };
}
