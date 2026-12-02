import js from "@eslint/js";
import globals from "globals";
import reactHooks from "eslint-plugin-react-hooks";
import tseslint from "typescript-eslint";

export default tseslint.config(
  { ignores: ["dist", "node_modules", "playwright-report", "test-results", "public"] },
  {
    files: ["**/*.{ts,tsx}"],
    extends: [js.configs.recommended, ...tseslint.configs.recommended],
    languageOptions: { ecmaVersion: 2022, globals: { ...globals.browser } },
    plugins: { "react-hooks": reactHooks },
    rules: {
      ...reactHooks.configs.recommended.rules,
      "@typescript-eslint/no-unused-vars": ["error", { argsIgnorePattern: "^_" }],
      "no-restricted-syntax": [
        "error",
        {
          selector: "ImportExpression[source.value=/auth\\/dev\\//]",
          message: "Import the dev sign-in only through src/auth/index.ts.",
        },
      ],
      "no-restricted-imports": [
        "error",
        { patterns: [{ group: ["**/auth/dev/*", "./dev/*"], message: "Import the dev sign-in only through src/auth/index.ts." }] },
      ],
    },
  },
  {
    files: ["src/auth/index.ts", "src/auth/dev/**"],
    rules: { "no-restricted-syntax": "off", "no-restricted-imports": "off" },
  },
  {
    files: ["e2e/**/*.ts", "*.config.ts", "scripts/**/*.{js,mjs}"],
    languageOptions: { globals: { ...globals.node } },
  },
  {
    files: ["scripts/**/*.{js,mjs}"],
    extends: [js.configs.recommended],
  },
);
