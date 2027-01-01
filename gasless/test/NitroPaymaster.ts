import { expect } from "chai";
import { hexConcat, parseEther } from "ethers/lib/utils";
import { ethers, network } from "hardhat";
import {
  Counter__factory,
  EntryPoint__factory,
  NitroPaymaster__factory,
} from "../typechain-types";

function deployedAddress(name: string): string {
  const address = process.env[name];
  if (!address || !ethers.utils.isAddress(address)) {
    throw new Error("Set " + name + " to the deployed contract address");
  }
  return address;
}

describe("NitroPaymaster on Orbit", function () {
  it("sponsors an increment and charges the paymaster deposit", async function () {
    if (network.name !== "orbit") this.skip();
    const [owner, user] = await ethers.getSigners();
    if (!owner || !user) {
      throw new Error(
        "Set ORBIT_OWNER_KEY and ORBIT_USER_KEY for the Orbit test"
      );
    }

    const counter = Counter__factory.connect(
      deployedAddress("ORBIT_COUNTER"),
      user
    );
    const entryPoint = EntryPoint__factory.connect(
      deployedAddress("ORBIT_ENTRYPOINT"),
      owner
    );
    const paymaster = NitroPaymaster__factory.connect(
      deployedAddress("ORBIT_PAYMASTER"),
      owner
    );
    expect(await paymaster.entryPoint()).to.equal(entryPoint.address);
    const depositAmount = parseEther("0.01");
    const info = await entryPoint.getDepositInfo(paymaster.address);
    if (!info.staked) {
      await (await paymaster.addStake(1, { value: parseEther("0.11") })).wait();
    }
    if (info.deposit.lt(depositAmount)) {
      await (
        await entryPoint.depositTo(paymaster.address, { value: depositAmount })
      ).wait();
    }
    await (await paymaster.addAvailAddr(counter.address)).wait();

    const maxFeePerGas = 100000000;
    const op = {
      callContract: counter.address,
      callData: counter.interface.encodeFunctionData("incrementCounter"),
      callGasLimit: ethers.BigNumber.from(100000),
      verificationGasLimit: ethers.BigNumber.from(100000),
      preVerificationGas: ethers.BigNumber.from(60000),
      maxFeePerGas,
      maxPriorityFeePerGas: 0,
      paymasterAndData: hexConcat([paymaster.address, "0x1234"]),
    };

    const simulation = entryPoint.connect(
      ethers.constants.AddressZero
    ).callStatic;
    op.callGasLimit = await simulation.simulateCallContract(op);
    const { preOpGas } = await simulation.simulateValidation(op, {
      gasPrice: 0,
    });
    op.verificationGasLimit = preOpGas;
    const total = await entryPoint.estimateGas.handleOp(op, { gasPrice: 0 });
    op.preVerificationGas = total.sub(op.callGasLimit).sub(preOpGas);

    const before = await counter.getCount();
    const initialDeposit = await entryPoint.balanceOf(paymaster.address);
    const tx = await entryPoint
      .connect(user)
      .handleOp(op, { gasLimit: total, gasPrice: 0 });
    const receipt = await tx.wait();
    expect(receipt.status).to.equal(1);
    expect(await counter.getCount()).to.equal(before.add(1));
    const deposit = await entryPoint.balanceOf(paymaster.address);
    expect(initialDeposit.sub(deposit)).to.be.gt(
      receipt.gasUsed.mul(maxFeePerGas)
    );
  });
});
