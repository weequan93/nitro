import { expect } from "chai";
import { deployCounter } from "../scripts/util";

describe("Counter", function () {
  it("increments the count", async function () {
    const counter = await deployCounter();
    const before = await counter.getCount();
    await (await counter.incrementCounter()).wait();
    expect(await counter.getCount()).to.equal(before.add(1));
  });
});
