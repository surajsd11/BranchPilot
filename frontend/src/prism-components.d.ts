// Prism's language components register themselves onto the global Prism as a
// side effect and export nothing; @types/prismjs does not declare them.
declare module "prismjs/components/*";
