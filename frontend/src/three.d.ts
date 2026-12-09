// `three` ships no bundled type declarations, and we deliberately avoid adding
// the heavy `@types/three` devDependency: it would force a package-lock change
// and a full `npm ci` on every remote (gpu-server) build. The graph canvas uses a
// small, stable geometry surface, so we declare exactly that here (real types,
// not `any`). If three usage grows substantially, swap this for @types/three.
declare module "three" {
  export class Texture {
    anisotropy: number;
  }
  export class CanvasTexture extends Texture {
    constructor(canvas: HTMLCanvasElement | HTMLImageElement);
  }
  export class SpriteMaterial {
    constructor(parameters?: { map?: Texture; depthWrite?: boolean; transparent?: boolean });
  }
  export class Object3D {
    frustumCulled: boolean;
    scale: { set(x: number, y: number, z: number): void };
  }
  export class Material {
    opacity: number;
    transparent: boolean;
  }
  export class MeshBasicMaterial extends Material {
    constructor(parameters?: { color?: string; opacity?: number; transparent?: boolean });
  }
  export class BufferGeometry {
    center(): this;
  }
  export class SphereGeometry extends BufferGeometry {
    constructor(radius?: number, widthSegments?: number, heightSegments?: number);
  }
  export class OctahedronGeometry extends BufferGeometry {
    constructor(radius?: number, detail?: number);
  }
  export class Shape {
    moveTo(x: number, y: number): this;
    lineTo(x: number, y: number): this;
    quadraticCurveTo(cpx: number, cpy: number, x: number, y: number): this;
  }
  export class ExtrudeGeometry extends BufferGeometry {
    constructor(
      shape: Shape,
      options?: {
        depth?: number;
        bevelEnabled?: boolean;
        bevelSegments?: number;
        bevelSize?: number;
        bevelThickness?: number;
      }
    );
  }
  export class Mesh extends Object3D {
    material: Material | Material[];
    constructor(geometry: BufferGeometry, material: Material);
  }
  export class Sprite extends Object3D {
    constructor(material?: SpriteMaterial);
  }
}
