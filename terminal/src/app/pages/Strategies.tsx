import { Box, Card, SimpleGrid, Table, Text, Title } from "@mantine/core";
import { useMemo } from "react";
import { useGetBalanceQuery } from "../../features/balanceApiSlice";
import { useGetAlgoRankingQuery } from "../../features/bots/botsApiSlice";
import { roundDecimals } from "../../utils/math";
import CardLoadingSpinner from "../components/CardLoadingSpinner";
import { useBinquantStrategyNames } from "../hooks/useBinquantStrategyNames";

const Strategies = () => {
  const { data: accountData } = useGetBalanceQuery();

  const { data: algoRanking, isLoading: loadingAlgoRanking } =
    useGetAlgoRankingQuery();

  const {
    strategyNames,
    isLoading: loadingStrategyNames,
    error: strategyNamesError,
  } = useBinquantStrategyNames();

  const filteredAlgoRanking = useMemo(
    () =>
      algoRanking?.filter(
        ({ name }) =>
          name === "terminal" || strategyNames.has(name.toLowerCase()),
      ) ?? [],
    [algoRanking, strategyNames],
  );

  const topAlgoCounts = new Set(
    filteredAlgoRanking
      .map(({ count }) => count)
      .sort((a, b) => b - a)
      .slice(0, 3),
  );

  return (
    <div className="content">
      <SimpleGrid cols={{ base: 1, lg: 2 }}>
        {(loadingAlgoRanking ||
          loadingStrategyNames ||
          strategyNamesError ||
          filteredAlgoRanking.length > 0) && (
          <Box className="strategy-ranking">
            {loadingAlgoRanking || loadingStrategyNames ? (
              <CardLoadingSpinner label="strategy ranking" />
            ) : (
              <Card mb="md">
                <Box mb="sm">
                  <Title
                    order={5}
                    display="flex"
                    style={{
                      alignItems: "center",
                      gap: 8,
                    }}
                  >
                    <Box
                      c="warning.9"
                      className="fa-solid fa-trophy"
                      component="i"
                    />

                    <span>Strategy ranking</span>
                  </Title>

                  <Text c="dimmed">
                    Strategies executed by Binquant and bots created in Terminal
                  </Text>
                </Box>

                <Box>
                  {strategyNamesError ? (
                    <Text role="alert" c="danger.8">
                      {strategyNamesError}
                    </Text>
                  ) : (
                    <Box className="table-scroll">
                      <Table highlightOnHover>
                        <Table.Thead>
                          <Table.Tr>
                            <Table.Th>#</Table.Th>

                            <Table.Th>Name</Table.Th>

                            <Table.Th ta="right">Count</Table.Th>

                            <Table.Th ta="right">
                              Profit ({accountData?.fiat_currency})
                            </Table.Th>

                            <Table.Th ta="right">Performance</Table.Th>
                          </Table.Tr>
                        </Table.Thead>

                        <Table.Tbody>
                          {filteredAlgoRanking.map(
                            ({ name, count, bot_profit }, index) => (
                              <Table.Tr
                                key={name}
                                className={
                                  topAlgoCounts.has(count)
                                    ? "table-secondary text-white"
                                    : ""
                                }
                              >
                                <Table.Td>{index + 1}</Table.Td>

                                <Table.Td>{name}</Table.Td>

                                <Table.Td ta="right">{count}</Table.Td>

                                <Table.Td ta="right">
                                  {roundDecimals(bot_profit, 2)}%
                                </Table.Td>

                                <Table.Td ta="right">
                                  {count > 0
                                    ? ((bot_profit / count) * 100).toFixed(2) +
                                      "%"
                                    : ""}
                                </Table.Td>
                              </Table.Tr>
                            ),
                          )}
                        </Table.Tbody>
                      </Table>
                    </Box>
                  )}
                </Box>
              </Card>
            )}
          </Box>
        )}
      </SimpleGrid>
    </div>
  );
};

export default Strategies;
