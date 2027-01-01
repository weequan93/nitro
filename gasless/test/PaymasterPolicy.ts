import { expect } from "chai";
import { ethers } from "hardhat";
import { deployNitroPaymaster } from "../scripts/util";

describe("NitroPaymaster policy", function () {
  it("accepts only the configured EntryPoint and approved targets", async function () {
    // A local signer stands in for the ArbOS-dependent EntryPoint.
    const [, entryPoint, target] = await ethers.getSigners();
    const paymaster = await deployNitroPaymaster(entryPoint.address);
    const op = {
      callContract: target.address,
      callData: "0x",
      callGasLimit: 100000,
      verificationGasLimit: 100000,
      preVerificationGas: 60000,
      maxFeePerGas: 1,
      maxPriorityFeePerGas: 0,
      paymasterAndData: paymaster.address,
    };
    const caller = paymaster.connect(entryPoint);
    await expect(caller.validatePaymasterUserOp(op)).to.be.reverted;
    await (await paymaster.addAvailAddr(target.address)).wait();
    await expect(paymaster.validatePaymasterUserOp(op)).to.be.reverted;
    const { context, deadline } = await caller.validatePaymasterUserOp(op);
    expect(context).to.equal("0x");
    expect(deadline).to.equal(0);
  });
});
