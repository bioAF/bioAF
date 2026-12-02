import { render } from "@testing-library/react";
import { Bar, BarChart, Cell, XAxis, YAxis } from "recharts";

/**
 * Recharts flattens fragments among a chart's children with its own `react-is` (a peer dependency). A `react-is`
 * older than the installed React does not recognize that React's elements, so children wrapped in a fragment are
 * silently dropped: here every bar would fall back to the default fill. The declared `react-is` must match React.
 */

const DATA = [
  { name: "a", value: 3 },
  { name: "b", value: 5 },
];
const FILLS = ["#123456", "#abcdef"];

function fills(container: HTMLElement): string[] {
  return [...container.querySelectorAll(".recharts-bar-rectangle path")].map((p) => p.getAttribute("fill") ?? "");
}

function Chart({ wrapped }: { wrapped: boolean }) {
  const cells = DATA.map((d, i) => <Cell key={d.name} fill={FILLS[i]} />);
  return (
    <BarChart width={300} height={200} data={DATA}>
      <XAxis dataKey="name" />
      <YAxis />
      <Bar dataKey="value" isAnimationActive={false}>
        {wrapped ? <>{cells}</> : cells}
      </Bar>
    </BarChart>
  );
}

test("cells passed directly colour their bars", () => {
  const { container } = render(<Chart wrapped={false} />);
  expect(fills(container)).toEqual(FILLS);
});

test("cells wrapped in a fragment colour their bars too", () => {
  const { container } = render(<Chart wrapped />);
  expect(fills(container)).toEqual(FILLS);
});

test("the react-is Recharts resolves is the installed React's major", () => {
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const reactIs = require(require.resolve("react-is/package.json", { paths: [require.resolve("recharts")] }));
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const react = require("react/package.json");
  expect(reactIs.version.split(".")[0]).toBe(react.version.split(".")[0]);
});
