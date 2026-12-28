import { fixupConfigRules } from "@eslint/compat";
import typescriptEslint from "@typescript-eslint/eslint-plugin";
import tsParser from "@typescript-eslint/parser";
import globals from "globals";
import js from "@eslint/js";
import { FlatCompat } from "@eslint/eslintrc";

import { fileURLToPath } from "url";
import path from "path";
import jsxSiblingSpacing from "./eslint-jsx-spacing.js";

const _dirname = path.dirname(fileURLToPath(import.meta.url));

const compat = new FlatCompat({
  recommendedConfig: js.configs.recommended,
  allConfig: js.configs.all,
});

/** @type {import("eslint").Linter.Config[]} */
const config = [
  {
    ignores: [
      "**/dist",
      "charting_library/**",
      "package.json",
      "package-lock.json",
      "vite.config.ts",
    ],
  },
  ...fixupConfigRules(
    compat.extends(
      "eslint:recommended",
      "prettier",
      "plugin:react/recommended",
    ),
  ),
  {
    plugins: {
      "@typescript-eslint": typescriptEslint,
      local: { rules: { "jsx-sibling-spacing": jsxSiblingSpacing } },
    },
    languageOptions: {
      globals: {
        ...globals.node,
        ...globals.browser,
      },
      parser: tsParser,
      ecmaVersion: 6,
      sourceType: "module",
      parserOptions: {
        project: true,
        tsconfigRootDir: _dirname,
      },
    },

    rules: {
      "padding-line-between-statements": [
        "error",
        { blankLine: "always", prev: "import", next: "*" },
        { blankLine: "any", prev: "import", next: "import" },
        {
          blankLine: "always",
          prev: "*",
          next: ["const", "function", "class", "export"],
        },
        {
          blankLine: "always",
          prev: ["const", "function", "class", "export"],
          next: "*",
        },
        {
          blankLine: "always",
          prev: "*",
          next: ["multiline-block-like", "multiline-expression", "return"],
        },
        {
          blankLine: "always",
          prev: ["multiline-block-like", "multiline-expression"],
          next: "*",
        },
      ],
      "local/jsx-sibling-spacing": "error",
      "no-unused-vars": "off",
      "@typescript-eslint/no-unused-vars": "off",
      "@typescript-eslint/consistent-type-imports": [
        2,
        {
          fixStyle: "separate-type-imports",
        },
      ],
      "@typescript-eslint/no-restricted-imports": [
        2,
        {
          paths: [
            {
              name: "react-redux",
              importNames: ["useSelector", "useStore", "useDispatch"],
              message:
                "Please use pre-typed versions from `src/app/hooks.ts` instead.",
            },
          ],
        },
      ],
      // Allow React 17+ automatic JSX runtime
      "react/react-in-jsx-scope": "off",
    },
    settings: {
      react: {
        version: "detect",
        jsxRuntime: "automatic",
      },
    },
  },
  {
    files: ["**/*.{c,m,}{t,j}s", "**/*.{t,j}sx"],
  },
  {
    files: ["**/*{test,spec}.{t,j}s?(x)"],

    languageOptions: {
      globals: {
        ...globals.jest,
      },
    },
  },
];

export default config;
