import { deployCounter, deployEntryPoint, deployNitroPaymaster } from "./util";
import { parseEther } from "ethers/lib/utils";
import { network } from "hardhat";

async function main() {
  if (network.name !== "orbit" || !process.env.ORBIT_OWNER_KEY) {
    throw new Error("Use --network orbit and set ORBIT_OWNER_KEY");
  }
  const l1PricerFundsPoolAddress = "0xa4b00000000000000000000000000000000000f6";
  const entryPoint = await deployEntryPoint(l1PricerFundsPoolAddress, 1, 1);
  console.log(`Deploy EntryPoint contract: ${entryPoint.address}`);

  const nitroPaymaster = await deployNitroPaymaster(entryPoint.address);
  console.log(`Nitro Paymaster contract: ${nitroPaymaster.address}`);

  const depositAmount = parseEther("0.01");
  await (
    await entryPoint.depositTo(nitroPaymaster.address, {
      value: depositAmount,
    })
  ).wait();
  console.log(`Deposit to entrypoint for nitro paymaster, ${depositAmount}`);
  const deposit = await entryPoint.balanceOf(nitroPaymaster.address);
  console.log(`Paymaster's deposit: ${deposit}`);

  const stakeAmount = parseEther("0.011");
  await (
    await nitroPaymaster.addStake(99999999, {
      value: stakeAmount,
    })
  ).wait();
  console.log(`Add stake for nitroPaymaster: ${stakeAmount}`);

  const counter = await deployCounter();
  console.log(`Counter contract: ${counter.address}`);

  await (await nitroPaymaster.addAvailAddr(counter.address)).wait();
  console.log(
    `Add available target contract to nitroPaymaster: ${counter.address}`
  );
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
