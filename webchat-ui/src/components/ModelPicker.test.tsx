// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
import { ModelPicker } from "@/components/ModelPicker"
import { TooltipProvider } from "@/components/ui/tooltip"
import { FakeJarvis } from "@/test/fakeJarvis"
import { JarvisProvider } from "@/useJarvis"

// The model menu in the message box: the models of who answers now, one of them chosen.

function mount(fake: FakeJarvis) {
  vi.stubGlobal("fetch", fake.fetch)
  return render(
    <TooltipProvider>
      <JarvisProvider>
        <ModelPicker />
      </JarvisProvider>
    </TooltipProvider>,
  )
}

describe("the model menu", () => {
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it("offers only allowed modes in a menu and identifies cloud requests after switching", async () => {
    const fake = new FakeJarvis()
    fake.mode.enabled.push("codex")
    mount(fake)
    await userEvent.click(await screen.findByRole("button", { name: /Reply mode: Local/ }))
    const items = await screen.findAllByRole("menuitemradio")
    expect(items).toHaveLength(2)
    expect(items[0]!.getAttribute("aria-checked")).toBe("true")
    expect(items[1]!.textContent).toMatch(/Codex.*cloud/)
    await userEvent.click(items[1]!)
    expect(await screen.findByRole("button", { name: /Reply mode: Codex, cloud/ })).toBeTruthy()
    expect(screen.queryByRole("button", { name: /Effort:/ })).toBeNull()
  })

  it("keeps the API model read-only and shows no effort control", async () => {
    const fake = new FakeJarvis()
    fake.mode = { mode: "api", enabled: ["local", "api"] }
    fake.cloud = { mode: "api", ready: true, model: "configured", effort: "" }
    fake.cloudModels = [{ id: "configured", name: "My provider", is_default: true, description: "", efforts: [] }]
    mount(fake)
    expect(await screen.findByRole("button", { name: /Reply mode: API, cloud/ })).toBeTruthy()
    await userEvent.click(await screen.findByRole("button", { name: /Model: My provider/ }))
    expect((await screen.findByRole("menuitemradio")).getAttribute("aria-disabled")).toBe("true")
    expect(screen.queryByRole("button", { name: /Effort:/, hidden: true })).toBeNull()
  })

  it("offers an independent effort menu only when the chosen cloud model supports it", async () => {
    const fake = new FakeJarvis()
    fake.mode = { mode: "claude", enabled: ["local", "claude"] }
    fake.cloud = { mode: "claude", ready: true, model: "sonnet", effort: "high" }
    fake.cloudModels = [
      { id: "sonnet", name: "Sonnet", is_default: true, description: "",
        efforts: [{ id: "high", description: "", is_default: true }, { id: "low", description: "", is_default: false }] },
      { id: "haiku", name: "Haiku", is_default: false, description: "", efforts: [] },
    ]
    mount(fake)
    await userEvent.click(await screen.findByRole("button", { name: "Effort: High" }))
    await userEvent.click(await screen.findByRole("menuitemradio", { name: "Low" }))
    expect(fake.modelChoices).toContainEqual({ kind: "cloud", value: "sonnet", effort: "low" })
    await userEvent.click(await screen.findByRole("button", { name: "Model: Sonnet" }))
    await userEvent.click(await screen.findByRole("menuitemradio", { name: "Haiku" }))
    await screen.findByRole("button", { name: "Model: Haiku" })
    expect(screen.queryByRole("button", { name: /Effort:/ })).toBeNull()
  })

  it("names the model in use and switches to another one", async () => {
    const fake = new FakeJarvis()
    mount(fake)
    const trigger = await screen.findByRole("button", { name: /Model: Gemma 4 12B/ })
    await userEvent.click(trigger)
    const items = await screen.findAllByRole("menuitemradio")
    expect(items.map((i) => i.textContent)).toEqual([
      expect.stringContaining("Gemma 4 12B"),
      expect.stringContaining("Qwen 3.5 9B"),
      expect.stringContaining("Huge 70B"),
    ])
    expect(items[0]!.getAttribute("aria-checked")).toBe("true")
    await act(async () => fireEvent.click(items[1]!))
    await waitFor(() => expect(fake.modelChoices).toContainEqual({ kind: "local", value: "qwen" }))
  })

  it("shows a model that is not installed as such and does not offer it", async () => {
    const fake = new FakeJarvis()
    mount(fake)
    await userEvent.click(await screen.findByRole("button", { name: /Model:/ }))
    const huge = (await screen.findAllByRole("menuitemradio")).find((i) => i.textContent?.includes("Huge 70B"))!
    expect(huge.textContent).toContain("Not installed")
    expect(huge.getAttribute("aria-disabled")).toBe("true")
  })
})
