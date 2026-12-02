### Security

- Move the web application to Next.js 16 and React 19. Next.js 15 receives security fixes only until January 31,
  2027; Next.js 16 is the supported release line. Pages, sign-in, permissions, both PDF viewers, charts, uploads,
  downloads and the notebook pages behave as before. Next.js 16.4.6 and React 19.3.1 run on Node 24, and the
  production build still uses Webpack so the PDF viewers load their worker the same way.

### Maintenance

- Lint the frontend with ESLint 10 through `npm run lint` (`eslint src`), which replaces the removed `next lint`.
  The rules in force are unchanged. The React Compiler rules that the new hooks plugin recommends stay off until
  they are adopted as their own change.
- The frontend image smoke test now checks that the PDF worker is bundled and served as JavaScript, directly and
  through nginx.
