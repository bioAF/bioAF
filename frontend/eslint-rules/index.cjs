/** Local ESLint rules for the frontend. Registered as the `bioaf` plugin in eslint.config.mjs. */
module.exports = {
  rules: {
    "hand-rolled-action-button": require("./hand-rolled-action-button.cjs"),
  },
};
