// Point d'entrée de three.js pour le viewer 3D : seules les classes
// utilisées sont gardées dans static/vendor/three/three-viewer.min.js.
// Régénérer avec serveur/outils/maj_three.sh après un changement.
export {
  AmbientLight,
  Box3,
  Color,
  DirectionalLight,
  DoubleSide,
  HemisphereLight,
  Mesh,
  MeshPhongMaterial,
  PerspectiveCamera,
  Scene,
  SRGBColorSpace,
  Vector3,
  WebGLRenderer,
} from "three";
export { OrbitControls } from "three/addons/controls/OrbitControls.js";
export { DRACOLoader } from "three/addons/loaders/DRACOLoader.js";
