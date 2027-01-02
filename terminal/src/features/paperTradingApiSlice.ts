import { readApiResponse } from "../utils/api";
import type { StandardResponse } from "../utils/api.types";
import type { BotStatus } from "../utils/enums";
import type { AutotradeSettings } from "./autotradeApiSlice";
import type { BotActions } from "./bots/botActions";
import type { Bot } from "./bots/botInitialState";
import type {
  BotDetailsState,
  EditBotParams,
  SingleBotResponse,
} from "./bots/bots";
import { postBotAction, toCreatedBot, toEditedBot } from "./bots/botsApiSlice";
import { userApiSlice, userMutationQuery } from "./userApiSlice";

const PAPER_BOTS_URL = "/paper-trading";

const PAPER_SETTINGS_URL = "/autotrade-settings/paper-trading";

export const paperTradingApiSlice = userApiSlice.injectEndpoints({
  endpoints: (build) => ({
    getPaperBots: build.query<Bot[], BotStatus>({
      query: (status) => ({ url: PAPER_BOTS_URL, params: { status } }),
      providesTags: ["paper-bots"],
      transformResponse: (response: StandardResponse<Bot[]>) =>
        readApiResponse(response),
    }),
    getPaperBot: build.query<Bot | null, string>({
      query: (id) => ({ url: `${PAPER_BOTS_URL}/${id}` }),
      providesTags: ["paper-bots"],
      transformResponse: (response: StandardResponse<Bot | null>) =>
        readApiResponse(response),
    }),
    createPaperBot: build.mutation<SingleBotResponse, Bot>({
      query: (body) => ({ url: PAPER_BOTS_URL, method: "POST", body }),
      invalidatesTags: ["paper-bots"],
      transformResponse: toCreatedBot,
    }),
    editPaperBot: build.mutation<SingleBotResponse | null, EditBotParams>({
      query: ({ body, id }) => ({
        url: `${PAPER_BOTS_URL}/${id}`,
        method: "PUT",
        body,
      }),
      invalidatesTags: ["paper-bots"],
      transformResponse: toEditedBot,
    }),
    deletePaperBots: build.mutation<void, string[]>({
      queryFn: (ids, api, extraOptions) =>
        userMutationQuery<void>(
          { url: PAPER_BOTS_URL, method: "DELETE", body: { ids } },
          api,
          extraOptions,
          "Deleting paper bots failed",
        ),
      invalidatesTags: ["paper-bots"],
    }),
    activatePaperBot: build.mutation<BotDetailsState, string>({
      queryFn: (id, api, extraOptions) =>
        postBotAction(
          `${PAPER_BOTS_URL}/activate/${id}`,
          "Paper bot activation failed",
          api,
          extraOptions,
        ),
      invalidatesTags: ["paper-bots"],
    }),
    deactivatePaperBot: build.mutation<SingleBotResponse, string>({
      queryFn: (id, api, extraOptions) =>
        postBotAction(
          `${PAPER_BOTS_URL}/deactivate/${id}`,
          "Closing paper bot failed",
          api,
          extraOptions,
        ),
      invalidatesTags: ["paper-bots"],
    }),
    getPaperSettings: build.query<AutotradeSettings, void>({
      query: () => ({ url: PAPER_SETTINGS_URL }),
      providesTags: ["paper-settings"],
      transformResponse: (response: StandardResponse<AutotradeSettings>) =>
        readApiResponse(response),
    }),
    editPaperSettings: build.mutation<void, AutotradeSettings>({
      queryFn: (body, api, extraOptions) =>
        userMutationQuery<void>(
          { url: PAPER_SETTINGS_URL, method: "PUT", body },
          api,
          extraOptions,
          "Saving paper settings failed",
        ),
      invalidatesTags: ["paper-settings"],
    }),
  }),
});

export const {
  useGetPaperBotsQuery,
  useGetPaperBotQuery,
  useDeactivatePaperBotMutation,
  useDeletePaperBotsMutation,
  useGetPaperSettingsQuery,
  useEditPaperSettingsMutation,
} = paperTradingApiSlice;

export const paperBotActions: BotActions = {
  useCreateBot: paperTradingApiSlice.useCreatePaperBotMutation,
  useEditBot: paperTradingApiSlice.useEditPaperBotMutation,
  useActivateBot: paperTradingApiSlice.useActivatePaperBotMutation,
  useDeactivateBot: paperTradingApiSlice.useDeactivatePaperBotMutation,
  editPath: (botId) => `/paper-trading/${botId}`,
};
