import { fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { DataTable, type Column } from "./DataTable";
import { CheckboxTreeFilter, treeLeaves, treeSummary, type TreeGroup } from "./FilterBar";
import { PersonaChip } from "./PersonaMark";
import { TabPanel, Tabs } from "./Tabs";

interface Row {
  id: string;
  n: number;
}
const cols: Column<Row>[] = [
  { id: "id", header: "Lead", cell: (r) => r.id },
  { id: "n", header: "Calls", num: true, cell: (r) => r.n, sortKey: "n" },
];

describe("DataTable", () => {
  it("renders a row header, labelled cells, sort buttons and the keyset footer", () => {
    const onLoadMore = vi.fn();
    const onSort = vi.fn();
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <DataTable
          caption="Leads"
          columns={cols}
          rows={[{ id: "SYN-1", n: 3 }, { id: "SYN-2", n: 0 }]}
          getRowId={(r) => r.id}
          sort={{ key: "n", dir: "desc" }}
          onSort={onSort}
          footer={{ shown: 2, total: 120, hasMore: true, loadingMore: false, onLoadMore, noun: "leads" }}
        />
      </MemoryRouter>,
    );
    const table = screen.getByRole("table", { name: "Leads" });
    expect(within(table).getByRole("rowheader", { name: "SYN-1" })).toBeInTheDocument();
    expect(within(table).getByRole("columnheader", { name: /Calls/ })).toHaveAttribute("aria-sort", "descending");
    fireEvent.click(within(table).getByRole("button", { name: /Calls/ }));
    expect(onSort).toHaveBeenCalledWith("n");
    expect(screen.getByText("Showing 2 of 120 leads")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(onLoadMore).toHaveBeenCalledOnce();
  });
});

describe("CheckboxTreeFilter", () => {
  const groups: TreeGroup[] = [
    { id: "dcd", label: "Discovery call done", count: 4 },
    { id: "fu", label: "Follow up", children: [{ id: "fu:a", label: "Follow up" }, { id: "fu:b", label: "Callback" }] },
  ];

  function Harness() {
    const [sel, setSel] = useState(new Set(treeLeaves(groups)));
    return <CheckboxTreeFilter label="Lead status" groups={groups} selected={sel} onChange={setSel} />;
  }

  it("opens, clears, checks all and checks a parent's children", () => {
    render(<Harness />);
    const button = screen.getByRole("button", { name: "Lead status: All" });
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(screen.getByRole("button", { name: "Lead status: None" })).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("checkbox", { name: "Follow up" })[0] as HTMLElement);
    // one whole group checked: the button names it
    expect(screen.getByRole("button", { name: "Lead status: Follow up" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: "Discovery call done 4" }));
    expect(screen.getByRole("button", { name: "Lead status: All" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: "Callback" }));
    expect(screen.getByRole("button", { name: "Lead status: 2 of 3" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Check all" }));
    expect(screen.getByRole("button", { name: "Lead status: All" })).toBeInTheDocument();
  });

  it("names the one choice in the button, and counts otherwise", () => {
    const all = new Set(treeLeaves(groups));
    expect(treeSummary(groups, all)).toBe("All");
    expect(treeSummary(groups, new Set())).toBe("None");
    expect(treeSummary(groups, new Set(["dcd"]))).toBe("Discovery call done");
    expect(treeSummary(groups, new Set(["fu:a", "fu:b"]))).toBe("Follow up");
    expect(treeSummary(groups, new Set(["fu:b"]))).toBe("Callback");
    expect(treeSummary(groups, new Set(["dcd", "fu:b"]))).toBe("2 of 3");
    expect(treeSummary(groups, new Set(["dcd", "not-a-leaf"]))).toBe("Discovery call done");
  });

  it("a preset button checks exactly its boxes and the button names an exact match only", () => {
    const wide: TreeGroup[] = [...groups, { id: "other", label: "Other statuses", count: 2 }];
    const preset = { label: "Working statuses", ids: ["dcd", "fu:a", "fu:b"] };
    function PresetHarness() {
      const [sel, setSel] = useState(new Set(treeLeaves(wide)));
      return <CheckboxTreeFilter label="Lead status" groups={wide} selected={sel} onChange={setSel} presets={[preset]} />;
    }
    render(<PresetHarness />);
    fireEvent.click(screen.getByRole("button", { name: "Lead status: All" }));
    fireEvent.click(screen.getByRole("button", { name: "Working statuses" }));
    expect(screen.getByRole("button", { name: "Lead status: Working statuses" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Other statuses 2" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Discovery call done 4" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Callback" })).toBeChecked();
    // one box fewer: no longer the preset
    fireEvent.click(screen.getByRole("checkbox", { name: "Callback" }));
    expect(screen.getByRole("button", { name: "Lead status: 2 of 4" })).toBeInTheDocument();
    expect(treeSummary(wide, new Set(["dcd", "fu:a", "fu:b", "other"]), [preset])).toBe("All");
  });
});

describe("Tabs", () => {
  it("moves with the arrow keys and shows one panel", () => {
    function Harness() {
      const [tab, setTab] = useState("a");
      return (
        <>
          <Tabs label="Lead" tabs={[{ id: "a", label: "Overview" }, { id: "b", label: "Activity" }]} selected={tab} onSelect={setTab} />
          <TabPanel id="a" selected={tab}>
            first
          </TabPanel>
          <TabPanel id="b" selected={tab}>
            second
          </TabPanel>
        </>
      );
    }
    render(<Harness />);
    expect(screen.getByRole("tab", { name: "Overview" })).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(screen.getByRole("tab", { name: "Overview" }), { key: "ArrowRight" });
    expect(screen.getByRole("tab", { name: "Activity" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tabpanel")).toHaveTextContent("second");
  });

  it("says how a tab was chosen, and reads a count after the name", () => {
    const seen: [string, string][] = [];
    render(
      <Tabs
        label="Lead"
        tabs={[
          { id: "a", label: "First", count: { text: "3 open", words: "promises" } },
          { id: "b", label: "Second", count: { text: "22" } },
          { id: "c", label: "Third" },
        ]}
        selected="a"
        onSelect={(id, via) => seen.push([id, via])}
      />,
    );
    expect(screen.getByRole("tab", { name: "First 3 open promises" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Second 22" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Third" }));
    fireEvent.keyDown(screen.getByRole("tab", { name: /^First/ }), { key: "End" });
    fireEvent.keyDown(screen.getByRole("tab", { name: /^First/ }), { key: "ArrowLeft" });
    expect(seen).toEqual([
      ["c", "pointer"],
      ["c", "key"],
      ["c", "key"],
    ]);
  });
});

describe("PersonaChip", () => {
  it("shows the name from the data, coloured by code, with the low-confidence words", () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <PersonaChip code="P13" name="Synthetic persona 13" low="Provisional" />
      </MemoryRouter>,
    );
    const chip = screen.getByText("Synthetic persona 13").closest(".pchip");
    expect(chip).toHaveClass("h-P03", "low");
    expect(screen.getByText("Provisional")).toBeInTheDocument();
  });
});
