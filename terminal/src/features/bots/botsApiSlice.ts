import type { StandardResponse } from "../../utils/api.types";
import { createEntityAdapter } from "@reduxjs/toolkit";
import type { BaseQueryApi } from "@reduxjs/toolkit/query";
import { notifification, readApiResponse } from "../../utils/api";
import { userApiSlice, userMutationQuery } from "../userApiSlice";
import type { Bot, BotEntity } from "./botInitialState";
import { computeBotNetCount, computeTotalProfit } from "./profits";
import { BotStatus } from "../../utils/enums";
import type {
  DefaultBotsResponse,
  EditBotParams,
  SingleBotResponse,
  GetBotsParams,
  BotDetailsState,
} from "./bots";

type GetBotsResponse = {
  bots: BotEntity;
  totalProfit: number;
  botNetCount: number;
};

export type AlgoRankingItem = {
  name: string;
  count: number;
  bot_profit: number;
};

// Shared with paper trading, whose bot routes answer in the same shapes.
export const toCreatedBot = ({
  data,
  message,
  error,
}: StandardResponse<Bot>): SingleBotResponse => {
  if (error && error === 1) {
    notifification("error", message);
  } else {
    notifification("success", message);
  }

  return { bot: data };
};

export const toEditedBot = ({
  data,
  message,
  error,
}: StandardResponse<Bot>): SingleBotResponse | null => {
  if (error && error === 1) {
    notifification("error", message);

    return null;
  }

  notifification("success", message);

  return { bot: data };
};

/** Activate or deactivate a bot: both answer with the bot as it is now. */
export const postBotAction = async (
  url: string,
  fallbackMessage: string,
  api: BaseQueryApi,
  extraOptions: unknown,
) => {
  const result = await userMutationQuery<Bot>(
    { url, method: "POST" },
    api,
    extraOptions,
    fallbackMessage,
  );

  return "error" in result ? result : { data: { bot: result.data } };
};

export const botsAdapter = createEntityAdapter<Bot>({
  sortComparer: false,
});

export const botsApiSlice = userApiSlice.injectEndpoints({
  endpoints: (build) => ({
    getBots: build.query<GetBotsResponse, Partial<GetBotsParams>>({
      query: ({
        status = BotStatus.ALL,
        startDate = undefined,
        endDate = undefined,
      } = {}) => {
        const params = {
          status,
          ...(startDate != null ? { start_date: startDate } : {}),
          ...(endDate != null ? { end_date: endDate } : {}),
        };

        return {
          url: `${import.meta.env.VITE_GET_BOTS}` || "/bots",
          params,
        };
      },
      providesTags: ["bots"],
      transformResponse: ({ data, message, error }) => {
        if (error && error === 1) {
          notifification("error", message);
        }

        const totalProfit = computeTotalProfit(data);

        const botNetCount = computeBotNetCount(data);

        // normalize [] -> {}
        const bots = botsAdapter.setAll(botsAdapter.getInitialState(), data);

        return { bots, totalProfit, botNetCount };
      },
    }),
    getOneBySymbol: build.query<SingleBotResponse, string>({
      query: (symbol) => ({
        url: `${import.meta.env.VITE_GET_BOTS}/symbol/${symbol}`,
        method: "GET",
      }),
      providesTags: (result) =>
        result?.bot ? [{ type: "bot", id: result.bot.id }] : [],
      transformResponse: ({ data, message, error }) => {
        if (error && error === 1) {
          notifification("error", message);
        }

        return {
          bot: data,
        };
      },
    }),
    getSingleBot: build.query<SingleBotResponse, string>({
      query: (id) => ({
        url: `${import.meta.env.VITE_GET_BOTS}/${id}`,
        method: "GET",
      }),
      providesTags: (result) =>
        result?.bot ? [{ type: "bot", id: result.bot.id }] : [],
      transformResponse: ({ data, message, error }) => {
        if (error && error === 1) {
          notifification("error", message);
        }

        return {
          bot: data,
        };
      },
    }),
    createBot: build.mutation<SingleBotResponse, Bot>({
      query: (body) => ({
        url: import.meta.env.VITE_GET_BOTS,
        method: "POST",
        body,
      }),
      invalidatesTags: ["bots"],
      transformResponse: toCreatedBot,
    }),
    editBot: build.mutation<SingleBotResponse | null, EditBotParams>({
      query: ({ body, id }) => ({
        url: `${import.meta.env.VITE_GET_BOTS}/${id}`,
        method: "PUT",
        body,
      }),
      invalidatesTags: (_result, _error, { id }) => [
        "bots",
        { type: "bot", id },
      ],
      transformResponse: toEditedBot,
    }),
    deleteBot: build.mutation<DefaultBotsResponse, string[]>({
      query: (ids) => ({
        url: `${import.meta.env.VITE_GET_BOTS}` || "/bot",
        method: "DELETE",
        body: { ids },
      }),
      invalidatesTags: (_result, _error, ids) => [
        "bots",
        ...ids.map((id) => ({ type: "bot" as const, id })),
      ],
      transformResponse: (response: StandardResponse) =>
        readApiResponse(response, true),
    }),
    activateBot: build.mutation<BotDetailsState, string>({
      queryFn: (id, api, extraOptions) =>
        postBotAction(
          `${import.meta.env.VITE_ACTIVATE_BOT}/${id}`,
          "Bot activation failed",
          api,
          extraOptions,
        ),
      invalidatesTags: ["bots", "bot"],
    }),
    deactivateBot: build.mutation<SingleBotResponse, string>({
      queryFn: (id, api, extraOptions) =>
        postBotAction(
          `${import.meta.env.VITE_DEACTIVATE_BOT}/${id}`,
          "Closing bot failed",
          api,
          extraOptions,
        ),
      invalidatesTags: ["bots", "bot"],
    }),
    getAlgoRanking: build.query<AlgoRankingItem[], void>({
      query: () => ({
        url: import.meta.env.VITE_BOT_ALGO_RANKING || "/bot/algo-ranking",
        method: "GET",
      }),
      transformResponse: (response: { detail: AlgoRankingItem[] }) => {
        return response.detail;
      },
      transformErrorResponse: (error: {
        status: number;
        data: { detail: string };
      }) => {
        if (error.status >= 400) {
          notifification("error", error.data.detail);
        }

        return error;
      },
    }),
  }),
});

// Hooks generated by Redux
export const {
  useGetBotsQuery,
  useGetSingleBotQuery,
  useCreateBotMutation,
  useEditBotMutation,
  useDeleteBotMutation,
  useActivateBotMutation,
  useDeactivateBotMutation,
  useGetOneBySymbolQuery,
  useGetAlgoRankingQuery,
} = botsApiSlice;
