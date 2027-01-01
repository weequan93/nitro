import { HardhatUserConfig } from "hardhat/config";
import "@nomicfoundation/hardhat-toolbox";

const ownerKey = process.env.ORBIT_OWNER_KEY;
const userKey = process.env.ORBIT_USER_KEY;

const config: HardhatUserConfig = {
  solidity: "0.8.19",
  networks: {
    orbit: {
      chainId: 4633305839,
      url: "http://127.0.0.1:8449",
      accounts: ownerKey ? [ownerKey, ...(userKey ? [userKey] : [])] : [],
    },
  },
};

export default config;
